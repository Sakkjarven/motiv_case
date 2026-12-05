"""SSE chat entry point with a read-only boundary for the model."""
import json
import logging
import os
import re
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from .intent_classifier import BOUNDARY_TEXT, Intent, IntentClassifier, Scope
    from .read_policy import asks_for_external_subscriber, plan_reads
    from .stand_reads import StandProtocolError, is_bearer, open_stand_reads
else:
    from intent_classifier import BOUNDARY_TEXT, Intent, IntentClassifier, Scope
    from read_policy import asks_for_external_subscriber, plan_reads
    from stand_reads import StandProtocolError, is_bearer, open_stand_reads


STAND_URL = os.getenv("STAND_URL") or "http://localhost:8080"
ORIGINS = [item.strip() for item in os.getenv(
    "AGENT_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"
).split(",") if item.strip() and item.strip() != "*"]
app = FastAPI(title="Агент МОТИВ")
app.add_middleware(
    CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"],
)

classifier = IntentClassifier()
logger = logging.getLogger(__name__)

FOREIGN_REPLY = "Я могу проверять данные только номера, под которым вы вошли в приложение."
CLARIFY = "Уточните, что проверить: интернет, звонки, тариф, баланс или списания?"
_DOC_URLS = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)\S+", re.IGNORECASE)
_MARKUP = str.maketrans("", "", "<>[]{}*_`“”")
_DECIMAL = re.compile(r"-?\d{1,12}(?:[.,]\d{1,3})?")


class HistoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(max_length=1000)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=2000)
    history: list[HistoryItem] = Field(default_factory=list, max_length=20)


@app.exception_handler(RequestValidationError)
async def invalid_chat_input(_request, _exc):
    return JSONResponse(status_code=422, content={"detail": "Проверьте формат сообщения и истории чата."})


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    without_links = _DOC_URLS.sub("", value[: 4 * limit])
    return " ".join(without_links.translate(_MARKUP).split())[:limit]


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _decimal(value: object) -> Decimal | None:
    if type(value) not in {str, int, float}:
        return None
    raw = str(value).strip()
    if not _DECIMAL.fullmatch(raw):
        return None
    return Decimal(raw.replace(",", "."))


def _profile_rows(profile: dict, intents: tuple[Intent, ...]) -> list[dict]:
    billing = _object(profile.get("billing"))
    tariff = _object(_object(billing.get("tariff")).get("tariffPlan"))
    rows = []
    if Intent.TARIFF_INFO in intents:
        name = _text(tariff.get("name") or tariff.get("fullName"), 100)
        if name:
            rows.append({"label": "Тариф", "value": name})
    if Intent.BALANCE in intents:
        entries = billing.get("balance")
        if isinstance(entries, list) and 0 < len(entries) <= 25:
            amounts = [_decimal(_object(entry).get("sum")) for entry in entries]
            if all(amount is not None for amount in amounts):
                total = sum(amounts, Decimal(0))
                rows.append({"label": "Баланс", "value": f"{total:.2f} ₽".replace(".", ",")})
    if Intent.CHARGE_DATE in intents:
        date = _object(profile.get("roaming")).get("charge_date") or tariff.get("nextChargeDate")
        if isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}", date):
            rows.append({"label": "Следующее списание", "value": date})
    if Intent.PACKAGE_LIMIT in intents:
        packs = billing.get("resourcePack")
        if isinstance(packs, list):
            labels = {"гб": "ГБ", "мин": "мин", "sms": "SMS"}
            for entry in packs[:10]:
                pack = _object(entry)
                name = pack.get("unit_name")
                unit = labels.get(name.casefold()) if isinstance(name, str) else None
                amount = _decimal(pack.get("volume"))
                if unit is not None and amount is not None and amount >= 0:
                    rows.append({"label": f"Остаток, {unit}", "value": format(amount, "f")})
    return rows


async def handle(msg: ChatIn, bearer: str):
    if asks_for_external_subscriber(msg.message):
        yield {"type": "message", "text": FOREIGN_REPLY}
        return

    yield {"type": "status", "label": "Разбираю запрос…"}
    result = await classifier.classify(msg.message, [item.model_dump() for item in msg.history])
    if result.scope is Scope.OFF_TOPIC:
        yield {"type": "message", "text": BOUNDARY_TEXT}
        return

    plan = plan_reads(result, msg.message)
    if not plan.profile and not plan.knowledge:
        yield {"type": "message", "text": CLARIFY}
        return

    sent = False
    async with open_stand_reads(STAND_URL, bearer) as stand:
        if plan.profile:
            yield {"type": "status", "label": "Проверяю данные текущего номера…"}
            rows = _profile_rows(await stand.read_profile(), result.intents)
            if rows:
                yield {"type": "card", "title": "Данные по вашему номеру", "rows": rows}
                sent = True
        for topic in plan.knowledge:
            yield {"type": "status", "label": "Ищу инструкцию в базе знаний…"}
            articles = await stand.search_kb(topic)
            for article in articles[:1]:
                title = _text(article.get("title"), 100)
                excerpt = _text(article.get("text"), 500)
                if excerpt:
                    yield {"type": "message", "text": f"{title}\n\n{excerpt}" if title else excerpt}
                    sent = True
    if not sent:
        yield {"type": "message", "text": "Не удалось подтвердить ответ по доступным данным. Уточните вопрос."}


@app.post("/chat")
async def chat(body: ChatIn, authorization: str | None = Header(default=None)):
    if not is_bearer(authorization):
        raise HTTPException(status_code=401, detail="Требуется активная сессия абонента.")

    async def stream():
        try:
            async for event in handle(body, authorization):
                yield sse(event)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            message = "Войдите в приложение снова." if code in {401, 403} else "Стенд не подтвердил данные. Попробуйте позже."
            yield sse({"type": "error", "text": message})
        except (httpx.RequestError, StandProtocolError):
            yield sse({"type": "error", "text": "Данные сейчас недоступны. Попробуйте позже."})
        except Exception as exc:
            logger.warning("chat_failed", extra={"error_type": type(exc).__name__})
            yield sse({"type": "error", "text": "Не удалось обработать запрос. Попробуйте ещё раз."})

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/chat/proactive")
async def proactive(authorization: str = Header(...)):
    return None


@app.get("/health")
def health():
    return {"ok": True}
