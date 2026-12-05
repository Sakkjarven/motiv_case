"""SSE chat entry point with a read-only boundary for the model."""
import asyncio
import json
import logging
import os
import re
import secrets
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import APIRouter, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

if __package__:
    from . import conversations, session_routes, feedback
    from .db import Database
    from .sessions import SessionService, SessionStore
    from .stand_client import StandClient, StandError
    from .intent_classifier import BOUNDARY_TEXT, NO_SIGNAL, Classification, Intent, IntentClassifier, Scope
    from .read_policy import asks_for_external_subscriber, plan_reads
    from .stand_reads import StandProtocolError, is_bearer, open_stand_reads
    from .stand_reads import KnowledgeTopic, _validate_base_url
    from .chat_scenarios import internet_events, charge_events, payment_event, message, card, operator_button
    from .domain.billing import extract_billing, format_money
    from .dialog_contracts import ActionId, ContextMessage, SaveTurn, TurnContext, TurnInput
    from .dialog_turn import (
        ACTION_TEXT, DialogPorts, DialogResult, clean_context, clean_history_message, clean_saved_answer,
        clean_turn_text, run_turn,
    )
    from .model_client import complete
else:
    import conversations
    import session_routes
    import feedback
    from db import Database
    from sessions import SessionService, SessionStore
    from stand_client import StandClient, StandError
    from intent_classifier import BOUNDARY_TEXT, NO_SIGNAL, Classification, Intent, IntentClassifier, Scope
    from read_policy import asks_for_external_subscriber, plan_reads
    from stand_reads import StandProtocolError, is_bearer, open_stand_reads
    from stand_reads import KnowledgeTopic, _validate_base_url
    from chat_scenarios import internet_events, charge_events, payment_event, message, card, operator_button
    from domain.billing import extract_billing, format_money
    from dialog_contracts import ActionId, ContextMessage, SaveTurn, TurnContext, TurnInput
    from dialog_turn import (
        ACTION_TEXT, DialogPorts, DialogResult, clean_context, clean_history_message, clean_saved_answer,
        clean_turn_text, run_turn,
    )
    from model_client import complete


STAND_URL = os.getenv("STAND_URL") or "http://localhost:8080"


def _stand_verify() -> bool | str:
    """STAND_VERIFY: пусто — системные CA, иначе путь к CA-бандлу или false."""
    return os.getenv("STAND_VERIFY", "").strip() or True
ORIGINS = tuple(item.strip() for item in os.getenv(
    "APP_ORIGINS",
    os.getenv("AGENT_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"),
).split(",") if item.strip() and item.strip() != "*")
router = APIRouter()

classifier = IntentClassifier()
logger = logging.getLogger(__name__)
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

FOREIGN_REPLY = "Я могу проверять данные только номера, под которым вы вошли в приложение."
CLARIFY = "Не совсем понял запрос. Напишите, что случилось: интернет, связь, тариф, баланс или списания?"
CONNECTION_QUESTION = ("Что именно происходит: нет сети, не проходят исходящие или входящие звонки? "
                       "Укажите место и когда началась проблема. Если нужна помощь специалиста, передам результаты проверки.")
CONNECTION_SIGNAL_NOTE = "Сигнал телефона по данным номера определить нельзя."
CONNECTION_OPERATOR_OFFER = "Проблема со связью сохраняется. Передать обращение оператору?"
_DOC_URLS = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)\S+", re.IGNORECASE)
_MARKUP = str.maketrans("", "", "<>[]{}*_`“”")
_DECIMAL = re.compile(r"-?\d{1,12}(?:[.,]\d{1,3})?")


class HistoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(max_length=1000)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str | None = Field(default=None, min_length=1, max_length=2000)
    topic: Literal["internet", "calls", "charges", "other"] | None = None
    history: list[HistoryItem] = Field(default_factory=list, max_length=20)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=128)
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    action_id: ActionId | None = None

    @model_validator(mode="after")
    def one_input(self):
        if self.action_id is not None and self.topic is not None:
            raise ValueError("An action cannot be combined with a topic")
        if self.action_id is None and (self.message is None) == (self.topic is None):
            raise ValueError("Exactly one of message or topic is required")
        if self.message is not None and not self.message.strip():
            raise ValueError("Empty message")
        return self


async def invalid_chat_input(_request, _exc):
    return JSONResponse(status_code=422, content={"detail": "Проверьте формат запроса."})


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    without_links = _DOC_URLS.sub("", value[: 4 * limit])
    cleaned = " ".join(without_links.translate(_MARKUP).split())
    if len(cleaned) <= limit:
        return cleaned
    return ""


def _kb_answer(articles, topic):
    terms = {
        KnowledgeTopic.APN: r"apn|точк\w* доступа",
        KnowledgeTopic.TETHERING: r"модем|разда|точк\w* доступа",
        KnowledgeTopic.ROAMING: r"роуминг",
    }
    for article in articles:
        if topic is KnowledgeTopic.APN:
            for line in str(article.get("text") or "").splitlines():
                if re.search(r"точк\w* доступа.*\bAPN\b", line, re.I) and re.search(
                    r"(?<![\w.-])inet\.ycc\.ru(?![\w.-])", line, re.I
                ):
                    return "Для мобильного интернета укажите точку доступа APN: inet.ycc.ru."
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", str(article.get("text") or "")):
            if not re.search(terms[topic], sentence, re.I):
                continue
            if _DOC_URLS.search(sentence) or re.search(r"стенд|хакатон|enigma", sentence, re.I) or "…" in sentence or "..." in sentence:
                continue
            excerpt = _text(sentence, 200)
            if excerpt and excerpt.endswith((".", "!", "?")):
                return excerpt
    return "В базе знаний нет короткой подтверждённой инструкции по этому вопросу."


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
        fee = extract_billing(profile).subscription_kopecks
        rows.append({"label": "Абонплата", "value": format_money(fee) if fee is not None else "Нет данных"})
    if Intent.BALANCE in intents:
        entries = billing.get("balance")
        if isinstance(entries, list) and 0 < len(entries) <= 25:
            amounts = [_decimal(_object(entry).get("sum")) for entry in entries]
            if all(amount is not None for amount in amounts):
                total = extract_billing(profile).balance_kopecks
                if total is not None:
                    rows.append({"label": "Баланс", "value": format_money(total)})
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


def _input_text(msg: ChatIn) -> str:
    return msg.message or {
        "internet": "Не работает интернет", "calls": "Нет сети",
        "charges": "За что списали деньги", "other": "Здравствуйте",
    }[msg.topic]


def _connection_facts(profile: dict) -> str:
    facts = extract_billing(profile)
    parts = []
    if facts.balance_kopecks is not None:
        parts.append("баланс " + format_money(facts.balance_kopecks))
    billing = _object(profile.get("billing"))
    services = _object(billing.get("services"))
    entries = [item for key in ("service", "ownTariffService")
               for item in (services.get(key) if isinstance(services.get(key), list) else [])
               if isinstance(item, dict)]
    for service_id, label in ((1, "исходящие звонки"), (1256, "входящие звонки")):
        matches = [item["is_blocked"] for item in entries
                   if item.get("id") == service_id and isinstance(item.get("is_blocked"), bool)]
        if matches and len(set(matches)) == 1:
            parts.append(label + (" ограничены" if matches[0] else " подключены"))
    if not parts:
        return "Не удалось получить данные о балансе и услугах звонков."
    return "Проверил данные номера: " + "; ".join(parts) + "."


async def handle(msg: ChatIn, bearer: str):
    text = _input_text(msg)
    if asks_for_external_subscriber(text):
        yield {"type": "message", "text": FOREIGN_REPLY, "outcome": "boundary"}
        return

    yield {"type": "status", "label": "Разбираю запрос"}
    # Explicit UI continuations are server-owned, not instructions from an LLM.
    if re.search(r"спасибо.*(?:работает|заработал)|помогло", text, re.I) and not re.search(r"не\s+помогло", text, re.I):
        yield message("Рад, что удалось помочь. Если появится другой вопрос — напишите.")
        return
    last_assistant = next((item.content for item in reversed(msg.history) if item.role == "assistant"), "")
    apn_failed = bool(re.search(r"\bне\s+помогл\w*\b", text, re.I) and
                      "Проверить результат настройки:" in last_assistant)
    connection_question = CONNECTION_QUESTION in last_assistant
    connection_advice = CONNECTION_SIGNAL_NOTE in last_assistant or (
        "Проверить сигнал сети по этим данным не могу." in last_assistant
    )
    connection_pending = connection_advice or CONNECTION_OPERATOR_OFFER in last_assistant
    connection_unresolved = connection_pending and bool(re.fullmatch(
        r"\s*(?:(?:авиарежим\s+)?не\s+помогл\w*|(?:после авиарежима\s+)?сеть\s+не\s+появилась"
        r"|(?:вс[её]\s+ещ[её]\s+)?нет\s+сети|(?:вс[её]\s+ещ[её]\s+)?не\s+работает)[\s!?.]*",
        text, re.I,
    ))
    operator_requested = bool(re.search(
        r"соедините.*оператор|нужен оператор"
        r"|^\s*(?:оператор|специалист)[\s!?.]*$",
        text, re.I,
    ))
    handoff_requested = apn_failed or operator_requested or bool(re.search(
        r"верн\w*.*(?:деньг|плат[её]ж)|перенести номер", text, re.I,
    ))
    if handoff_requested:
        yield {"type": "status", "label": "Подготавливаю данные для оператора"}
        async with open_stand_reads(STAND_URL, bearer) as stand:
            profile = await stand.read_profile()
        facts = extract_billing(profile)
        balance = format_money(facts.balance_kopecks) if facts.balance_kopecks is not None else "не подтверждён"
        summary = "Обращение требует оператора. Текущий баланс: " + balance
        checked = ["Профиль текущего абонента"]
        question = text
        if apn_failed:
            question = "Интернет не работает. После проверки APN абонент сообщил, что проблема осталась."
            summary += ". После проверки APN проблема осталась по сообщению абонента."
            checked.append("Абонент сообщил о проверке APN")
        elif operator_requested and (connection_question or connection_pending):
            recent = [item.content for item in msg.history[-4:] if item.role == "user"]
            reports = [_text(conversations.sanitize_replika(content), 180) for content in recent]
            details = " / ".join(report for report in reports if report)
            question = "Проблема с мобильной сетью или звонками."
            if details:
                question += " Со слов абонента: " + details
            summary = "Проблема с мобильной сетью или звонками. " + _connection_facts(profile)
        yield {"type": "handoff", "summary": summary,
               "question": _text(conversations.sanitize_replika(question), 500), "checked": checked, "intent": "operator_requested"}
        return
    if re.fullmatch(r"\s*(?:здравствуйте|здравствуй|привет|доброе утро|добрый день|добрый вечер|доброй ночи)[\s!.,?]*", text, re.I):
        yield message("Здравствуйте! Чем могу помочь? Выберите действие или напишите свой вопрос.", [
            {"kind": "reply", "label": "Проверить интернет", "text": "Не работает интернет"},
            {"kind": "reply", "label": "Проблема со связью", "text": "Нет сети"},
            {"kind": "reply", "label": "Разобрать списание", "text": "За что списали деньги"},
        ], outcome="needs_input")
        return
    if re.fullmatch(r"\s*(?:интернет|инет)\s*[?!.]*", text, re.I):
        yield message("Интернет пропал, работает медленно или хотите узнать остаток ГБ?", outcome="needs_input")
        return
    price_followup = re.fullmatch(
        r"\s*(?:а\s+|и\s+)?(?:сколько\s+(?:(?:он|она|оно|это)\s+)?сто\w*|"
        r"(?:какая|сколько)\s+(?:его|её|ее|у него|у неё|у нее)\s+(?:цена|стоимость|абонплата))\s*[?!.]*",
        text, re.I,
    )
    if price_followup:
        recent_user = next((item.content for item in reversed(msg.history) if item.role == "user"), "")
        recent_assistant = next((item.content for item in reversed(msg.history) if item.role == "assistant"), "")
        if re.search(r"\bтариф\w*", recent_user, re.I) and re.search(r"(?:^|\n)Тариф:", recent_assistant):
            async with open_stand_reads(STAND_URL, bearer) as stand:
                profile = await stand.read_profile()
            rows = _profile_rows(profile, (Intent.TARIFF_INFO,))
            yield {"type": "card", "title": "Стоимость тарифа", "rows": rows}
        else:
            yield message("Уточните, стоимость чего вы хотите узнать: тарифа или услуги?", outcome="needs_input")
        return
    classify_text = {"Мой тариф и условия": "Какой у меня тариф", "Тариф": "Какой у меня тариф",
                     "Настроить интернет / раздачу: Настроить мобильный интернет": "Настройки APN",
                     "Закончились гигабайты": "Пакет исчерпан",
                     "Остатки ГБ, минут и SMS": "Сколько осталось ГБ, минут и SMS",
                     "Добавить интернет": "Подключить пакет интернета",
                     "Управление роумингом": "Подключить услугу Роуминг"}.get(text, text)
    connection_detail = connection_question and bool(re.fullmatch(
        r"\s*(?:(?:со\s+)?вчера|сегодня|с\s+утра|(?:только\s+)?(?:входящие|исходящие)"
        r"(?:\s+звонки)?)[\s!?.]*",
        text, re.I,
    ))
    if msg.topic is None and (connection_unresolved or connection_detail):
        result = Classification(Scope.MOTIV, (Intent.NO_CONNECTION,))
    else:
        result = await classifier.classify(classify_text, [item.model_dump() for item in msg.history], msg.topic)
    if result.scope is Scope.OFF_TOPIC:
        yield {"type": "message", "text": BOUNDARY_TEXT, "outcome": "off_topic"}
        return

    if result.intents == (Intent.NUMBER_BLOCK,):
        yield message("Чтобы заблокировать или разблокировать номер, обратитесь к оператору. Передать обращение?",
                      [operator_button()], outcome="needs_input")
        return
    if result.intents == (Intent.CHANGE_TARIFF,):
        yield message("Помогу со сменой тарифа. Укажите, какой тариф вы хотите подключить, "
                      "или обратитесь к оператору за подбором.", [operator_button()], outcome="needs_input")
        return

    plan = plan_reads(result, text)
    direct_service = len(result.intents) == 1 and result.intents[0] in {Intent.ACTIVATE_SERVICE, Intent.DEACTIVATE_SERVICE}
    list_services = bool(re.search(r"мои.*услуги|проверить платные подписки", text, re.I))
    topup_requested = bool(re.fullmatch(r"пополнить(?: баланс)?", text.strip(), re.I))
    if (direct_service or list_services or topup_requested) and result.scope is not Scope.OFF_TOPIC:
        async with open_stand_reads(STAND_URL, bearer) as stand:
            profile = await stand.read_profile()
        facts = extract_billing(profile)
        if topup_requested:
            yield message("Выберите сумму пополнения. Оплату вы подтвердите на следующем шаге.",
                          [{"kind": "topup", "label": "Выбрать сумму"}])
            return
        if list_services:
            active = [o for o in facts.offers if o.is_active]
            yield card("Подключённые управляемые услуги", [{"label": o.name,
                        "value": f"{format_money(o.price_kopecks)}, {o.period}"} for o in active])
            yield message("Показаны услуги из доступного каталога. Для отключения выберите услугу.", [
                {"kind": "reply", "label": "Отключить «" + o.name + "»", "text": "Отключить услугу «" + o.name + "»"}
                for o in active if o.can_deactivate])
            return
        deactivate = result.intents[0] == Intent.DEACTIVATE_SERVICE
        candidates = [o for o in facts.offers if
                      (o.is_active and o.can_deactivate if deactivate else not o.is_active and o.can_activate)]
        exact = [o for o in candidates if o.name.casefold() in text.casefold()]
        if not exact and not deactivate and re.search(r"(?:3\s*гб|гиг|интернет)", text, re.I):
            exact = [o for o in candidates if o.service_id == 1740]
        if len(exact) != 1:
            yield message("Выберите конкретную услугу. Цена и условия будут показаны перед подтверждением.", [
                {"kind": "reply", "label": o.name, "text": ("Отключить" if deactivate else "Подключить") + " услугу «" + o.name + "»"}
                for o in candidates[:8]], outcome="needs_input")
            return
        offer = exact[0]
        yield card(offer.name, [{"label": "Стоимость", "value": "Отключение бесплатно" if deactivate else format_money(offer.price_kopecks)},
                               {"label": "Условия", "value": offer.conditions}],
                   [{"kind": "service", "label": "Отключить" if deactivate else "Подключить",
                     "service_id": offer.service_id, "action": "deactivate" if deactivate else "activate"}])
        return
    if not plan.profile and not plan.knowledge:
        yield {"type": "message", "text": CLARIFY, "outcome": "needs_input"}
        return

    sent = False
    async with open_stand_reads(STAND_URL, bearer) as stand:
        if plan.profile:
            yield {"type": "status", "label": "Проверяю данные текущего номера"}
            profile = await stand.read_profile()
            internet = bool({Intent.INTERNET_DOWN, Intent.SLOW_INTERNET}.intersection(result.intents))
            if internet:
                from_events, diagnosis = internet_events(profile, slow=Intent.SLOW_INTERNET in result.intents)
                for event in from_events:
                    yield event
                sent = True
                if diagnosis.cause == 8 and Intent.SLOW_INTERNET not in result.intents and KnowledgeTopic.APN not in plan.knowledge:
                    yield message(_kb_answer(await stand.search_kb(KnowledgeTopic.APN), KnowledgeTopic.APN))
            if Intent.DISPUTE_CHARGE in result.intents:
                for event in charge_events(profile, text):
                    yield event
                sent = True
            if Intent.PAYMENT_MISSING in result.intents:
                yield payment_event(profile)
                sent = True
            if Intent.NO_CONNECTION in result.intents and not internet:
                answer = _connection_facts(profile)
                buttons = [operator_button()]
                if connection_unresolved:
                    answer += " " + CONNECTION_OPERATOR_OFFER
                elif connection_question or re.search(NO_SIGNAL, text, re.I):
                    answer += " " + CONNECTION_SIGNAL_NOTE
                    answer += " Если ещё не пробовали, включите авиарежим на несколько секунд, затем выключите."
                    buttons.insert(0, {"kind": "reply", "label": "Сеть не появилась",
                                       "text": "После авиарежима сеть не появилась"})
                else:
                    answer += " " + CONNECTION_QUESTION
                yield message(answer, buttons, outcome="needs_input")
                sent = True
            rows = _profile_rows(profile, result.intents)
            if rows:
                yield {"type": "card", "title": "Данные по вашему номеру", "rows": rows}
                sent = True
        for topic in plan.knowledge:
            yield {"type": "status", "label": "Ищу инструкцию в базе знаний"}
            articles = await stand.search_kb(topic)
            yield message(_kb_answer(articles, topic))
            sent = True
    if not sent:
        yield message("Не удалось подтвердить ответ по доступным данным. Уточните вопрос.", [operator_button()], outcome="needs_input")



def _answer_text(event: dict) -> str:
    if event["type"] == "message":
        return event["text"]
    if event["type"] == "card":
        parts = [event["title"]]
        parts += [f"{row['label']}: {row['value']}" for row in event["rows"]]
        return "\n".join(parts)
    if event["type"] == "handoff":
        return "Обращение подготовлено для передачи оператору."
    return ""


def _display_blocks(events):
    clean = conversations.sanitize_replika
    return [
        {"type": "message", "text": clean(event["text"])} if event["type"] == "message" else
        {"type": "card", "title": clean(event["title"]), "rows": [
            {"label": clean(row["label"]), "value": clean(str(row["value"]))} for row in event["rows"]
        ]}
        for event in events if event["type"] in {"message", "card"}
    ]


async def _commit_events(body, request, session, context, response_id, events, user_text, outcome):
    repo = request.app.state.conversations
    proposed = next((event for event in events if event["type"] == "handoff"), None)
    events = [event for event in events if event["type"] != "handoff"]
    offer = None
    if proposed and body.conversation_id:
        clean = conversations.sanitize_replika
        payload = {key: clean(proposed[key]) for key in ("summary", "question", "intent")
                   if isinstance(proposed.get(key), str)}
        payload["checked"] = [clean(item) for item in proposed.get("checked") or [] if isinstance(item, str)]
        offer = {"id": secrets.token_hex(16), "payload": payload}
        events.append(message("Передать обращение оператору?"))
    elif proposed:
        events.append(message("Для передачи оператору откройте чат с сохранением истории."))
    if proposed:
        outcome = "needs_input"
    if body.conversation_id is None:
        return events
    answer = clean_saved_answer("\n\n".join(filter(None, map(_answer_text, events))))
    # The repository rebuilds history from persisted messages.
    command = SaveTurn(
        owner_id=session.owner_id, conversation_id=body.conversation_id,
        revision=context.revision - 1, user_text=user_text, assistant_text=answer,
        response_id=response_id, outcome=outcome, context=context,
    )
    saved = await repo.append_dialog_turn(
        command, session_id=session.id, request_id=body.request_id,
        blocks=_display_blocks(events), offer=offer,
        title_text=user_text if body.topic is None and body.action_id is None else None,
    )
    if not saved:
        return [{"type": "error", "text": "Ход уже сохранён или чат изменился. Обновите историю.",
                 "request_id": body.request_id}]
    if offer:
        events.append({"type": "handoff_offer", "action_id": offer["id"], **offer["payload"]})
    events.append({"type": "completion", "response_id": response_id, "request_id": body.request_id,
                   "conversation_id": body.conversation_id, "outcome": outcome,
                   "feedback_eligible": outcome == "answered"})
    return events


def _production_dialog_ports() -> DialogPorts:
    if __package__:
        from .answer_composer import compose_answer
        from .chat_evidence import collect_evidence
    else:
        from answer_composer import compose_answer
        from chat_evidence import collect_evidence
    return DialogPorts(model=complete, collect_evidence=collect_evidence, compose_answer=compose_answer)


async def _dialog_stream(body, request, authorization, session, context, response_id):
    yield sse({"type": "status", "label": "Разбираю запрос"})
    context = clean_context(context)
    conversation_id = body.conversation_id
    raw_text = _input_text(body)
    if asks_for_external_subscriber(raw_text):
        user_text = "Запрос о данных другого номера."
        result = DialogResult(
            [message(FOREIGN_REPLY, outcome="off_topic")],
            context.model_copy(update={"revision": context.revision + 1, "pending": None}), "off_topic",
        )
    else:
        user_text = clean_turn_text(raw_text, context)
        turn = TurnInput(text=user_text, menu_topic=body.topic, context=context, action_id=body.action_id)
        ports = request.app.state.dialog_ports or _production_dialog_ports()
        result = await run_turn(
            turn, ports=ports,
            open_reads=lambda: open_stand_reads(STAND_URL, authorization),
            trusted_context=conversation_id is not None,
            authenticated_session=session is not None,
        )

    history = [*context.history, ContextMessage(role="user", content=user_text[:500])]
    answer = clean_saved_answer("\n\n".join(filter(None, map(_answer_text, result.events))))
    if assistant := clean_history_message("assistant", answer, user_text):
        history.append(assistant)
    updated = clean_context(result.context.model_copy(update={"history": history[-8:]}))
    for event in await _commit_events(body, request, session, updated, response_id,
                                      result.events, user_text, result.outcome):
        yield sse(event)


@router.post("/chat")
async def chat(body: ChatIn, request: Request, authorization: str | None = Header(default=None)):
    session = None
    conversation_id = body.conversation_id
    repo = request.app.state.conversations
    if conversation_id is not None or request.cookies.get(session_routes.COOKIE_NAME):
        session_routes.check_csrf(request)
        session = await session_routes.require_session(request)
        authorization = f"Bearer {session.access_token}"
    if not is_bearer(authorization):
        raise HTTPException(status_code=401, detail="Требуется активная сессия абонента.")

    if body.action_id is not None:
        body = body.model_copy(update={"message": ACTION_TEXT[body.action_id]})
    context = None
    if conversation_id is not None:
        context = await repo.load_context(session.owner_id, conversation_id)
        if context is None:
            raise HTTPException(status_code=404, detail="Диалог не найден")
    elif request.app.state.dialog_v2:
        history = []
        raw_history = body.history[-9:]
        for index in range(max(0, len(raw_history) - 8), len(raw_history)):
            item = raw_history[index]
            previous = raw_history[index - 1].content if index else ""
            if cleaned := clean_history_message(item.role, item.content, previous):
                history.append(cleaned)
        context = TurnContext(history=history)

    async def stream():
        response_id = secrets.token_hex(16)
        outcome = "answered"
        try:
            if request.app.state.dialog_v2:
                async for event in _dialog_stream(body, request, authorization, session, context, response_id):
                    yield event
                return
            legacy_body = body
            if conversation_id is not None:
                legacy_body = body.model_copy(update={"history": [
                    HistoryItem(role=item.role, content=item.content) for item in context.history
                ]})
            buffered = []
            async for event in handle(legacy_body, authorization):
                if event["type"] in {"status", "error"}:
                    yield sse(event)
                    if event["type"] == "error":
                        return
                    continue
                if event["type"] == "handoff":
                    outcome = "handoff"
                elif outcome == "answered" and event.get("outcome"):
                    outcome = event["outcome"]
                buffered.append(event)
            next_context = TurnContext(revision=context.revision + 1) if context is not None else None
            for event in await _commit_events(body, request, session, next_context, response_id,
                                              buffered, _input_text(body), outcome):
                yield sse(event)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            text = "Войдите в приложение снова." if code in {401, 403} else "Не удалось получить данные. Попробуйте позже."
            yield sse({"type": "error", "text": text})
        except (httpx.RequestError, StandProtocolError):
            yield sse({"type": "error", "text": "Данные сейчас недоступны. Попробуйте позже."})
        except Exception as exc:
            logger.warning("chat_failed", extra={"error_type": type(exc).__name__})
            yield sse({"type": "error", "text": "Не удалось обработать запрос. Попробуйте ещё раз."})

    return StreamingResponse(
        stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/chat/proactive")
async def proactive():
    return None


class HandoffConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_id: str = Field(pattern=r"^[a-f0-9]{32}$")


@router.post("/conversations/{conversation_id}/handoff")
async def confirm_handoff(conversation_id: str, body: HandoffConfirmation, request: Request):
    session_routes.check_csrf(request)
    session = await session_routes.require_session(request)
    repo = request.app.state.conversations
    claim = await repo.claim_handoff(session.owner_id, session.id, conversation_id, body.action_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Действие не найдено")
    if "payload" not in claim:
        return claim

    async def submit():
        ticket_id = None
        try:
            ticket_id = await request.app.state.stand.submit_handoff(session.access_token, claim["payload"])
            status = "confirmed"
        except StandError as exc:
            status = "failed" if exc.status in {400, 401, 403, 404, 422} else "unknown"
        except Exception as exc:
            logger.warning("handoff_unconfirmed", extra={"error_type": type(exc).__name__})
            status = "unknown"
        await repo.finish_handoff(body.action_id, status, ticket_id)
        return {"status": status, "ticket_id": ticket_id}

    # A disconnected browser must not interrupt recording an upstream result.
    task = asyncio.create_task(submit())
    tasks = request.app.state.handoff_tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    result = await asyncio.shield(task)
    await session_routes.require_session(request)
    return result


@router.get("/health")
def health():
    return {"ok": True}


def create_app(
    stand: StandClient | None = None,
    db: Database | None = None,
    cookie_secure: bool | None = None,
    *,
    dialog_ports: DialogPorts | None = None,
) -> FastAPI:
    app = FastAPI(title="Агент МОТИВ")
    app.add_middleware(
        CORSMiddleware, allow_origins=ORIGINS, allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Session-Id"],
    )
    app.add_exception_handler(RequestValidationError, invalid_chat_input)
    db = db or Database(os.getenv("DATABASE_PATH", "agent.db"))
    stand_verify = _stand_verify()
    stand = stand or StandClient(
        base_url=_validate_base_url(STAND_URL),
        client_id=os.getenv("CLIENT_ID", ""),
        client_secret=os.getenv("CLIENT_SECRET", ""),
        verify=stand_verify,
    )
    app.state.db = db
    app.state.handoff_tasks = set()
    app.state.stand = stand
    app.state.session_service = SessionService(SessionStore(db), stand)
    app.state.conversations = conversations.SqliteConversationRepository(db)
    app.state.feedback = feedback.SqliteFeedbackRepository(db)
    app.state.dialog_ports = dialog_ports
    app.state.dialog_v2 = dialog_ports is not None or os.getenv("CHAT_DIALOG_V2") == "1"
    app.state.allowed_origins = ORIGINS
    app.state.cookie_secure = (
        os.getenv("SESSION_COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes", "on"}
        if cookie_secure is None else cookie_secure
    )
    for prefix in ("", "/api"):
        app.include_router(router, prefix=prefix)
        app.include_router(session_routes.router, prefix=prefix)
        app.include_router(conversations.router, prefix=prefix)
        app.include_router(feedback.router, prefix=prefix)
    return app


app = create_app()
