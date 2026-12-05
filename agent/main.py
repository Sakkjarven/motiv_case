"""SSE chat entry point with a read-only boundary for the model."""
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib import import_module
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
    from .stand_client import StandClient
    from .intent_classifier import BOUNDARY_TEXT, NO_SIGNAL, Classification, Intent, IntentClassifier, Scope
    from .read_policy import asks_for_external_subscriber, plan_reads
    from .stand_reads import StandProtocolError, is_bearer, open_stand_reads
    from .stand_reads import KnowledgeTopic, _validate_base_url
    from .chat_scenarios import internet_events, charge_events, payment_event, message, card, operator_button
    from .domain.billing import extract_billing, format_money
    from .dialog_contracts import ContextMessage, SaveTurn, Slots, TopicRequest, TurnContext, TurnInput, Understanding
    from .dialog_turn import (
        DialogPorts, DialogResult, clean_context, clean_history_message, clean_saved_answer, clean_turn_text, run_turn,
    )
    from .model_client import complete
    from .evidence_knowledge import collect_knowledge
    from .evidence_profile import collect_profile_evidence, scheduled_charge_date
    from .stand_reads import canonical_kb_country, kb_countries_in
    from .support_queries import (
        CALL_PRICE, CHARGE_REF, REFUND, REFUND_EXPLANATION, SERVICE_ACTION, SERVICE_LIST, TRANSFER, TRAVEL, TRAVEL_PLAN,
        charge_month, normalized, service_name,
    )
else:
    import conversations
    import session_routes
    import feedback
    from db import Database
    from sessions import SessionService, SessionStore
    from stand_client import StandClient
    from intent_classifier import BOUNDARY_TEXT, NO_SIGNAL, Classification, Intent, IntentClassifier, Scope
    from read_policy import asks_for_external_subscriber, plan_reads
    from stand_reads import StandProtocolError, is_bearer, open_stand_reads
    from stand_reads import KnowledgeTopic, _validate_base_url
    from chat_scenarios import internet_events, charge_events, payment_event, message, card, operator_button
    from domain.billing import extract_billing, format_money
    from dialog_contracts import ContextMessage, SaveTurn, Slots, TopicRequest, TurnContext, TurnInput, Understanding
    from dialog_turn import (
        DialogPorts, DialogResult, clean_context, clean_history_message, clean_saved_answer, clean_turn_text, run_turn,
    )
    from model_client import complete
    from evidence_knowledge import collect_knowledge
    from evidence_profile import collect_profile_evidence, scheduled_charge_date
    from stand_reads import canonical_kb_country, kb_countries_in
    from support_queries import (
        CALL_PRICE, CHARGE_REF, REFUND, REFUND_EXPLANATION, SERVICE_ACTION, SERVICE_LIST, TRANSFER, TRAVEL, TRAVEL_PLAN,
        charge_month, normalized, service_name,
    )


STAND_URL = os.getenv("STAND_URL") or "http://localhost:8080"
ORIGINS = tuple(item.strip() for item in os.getenv(
    "APP_ORIGINS",
    os.getenv("AGENT_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"),
).split(",") if item.strip() and item.strip() != "*")
router = APIRouter()

classifier = IntentClassifier()
logger = logging.getLogger(__name__)

FOREIGN_REPLY = "Я могу проверять данные только номера, под которым вы вошли в приложение."
CLARIFY = "Уточните, что проверить: интернет, звонки, тариф, баланс или списания?"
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

    @model_validator(mode="after")
    def one_input(self):
        if (self.message is None) == (self.topic is None):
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


def _profile_rows(profile: dict, intents: tuple[Intent, ...], *, this_month: bool = False) -> list[dict]:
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
        scheduled = scheduled_charge_date(profile)
        local = datetime.now(timezone(timedelta(hours=5)))
        if scheduled and scheduled < local.date():
            scheduled = None
        rows.append({"label": "Следующее списание", "value": scheduled.strftime("%d.%m.%Y") if scheduled else "Нет данных"})
        if scheduled and this_month and (scheduled.year, scheduled.month) != (local.year, local.month):
            rows.append({"label": "В текущем месяце", "value": "Следующее списание запланировано на другой месяц"})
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


def _subscriber_request(topic, intent=None, **slots) -> TopicRequest:
    return TopicRequest(topic=topic, intent=intent, refers_to=None, needs_articles=topic == "roaming",
                        slots=Slots(**(dict.fromkeys(Slots.model_fields) | slots)))


def _legacy_trip(text: str, history: list[HistoryItem]) -> TopicRequest | None:
    if SERVICE_ACTION.search(text):
        return None
    country = canonical_kb_country(text.rstrip("?!.,"))
    countries = kb_countries_in(text)
    has_trip = bool(TRAVEL_PLAN.search(text) or (TRAVEL.search(text) and countries))
    if has_trip:
        country = next(iter(countries)) if len(countries) == 1 else None
    aspect = (
        "calls" if CALL_PRICE.search(text) else "internet" if re.search(r"\bинтернет\w*\b", text)
        else "sms" if re.search(r"\b(?:sms|смс)\b", text) else None
    )
    def about_rates(line: str) -> bool:
        return bool(
            re.fullmatch(r"(?:[аи]\s+)?(?:интернет|звонки|sms|смс)[?!.,]*", line)
            or re.search(r"\b(?:сто\w*|цен\w*)\b", line) and not re.search(r"\b(?:мой|свой)\s+тариф", line)
        )

    if not country and not has_trip and aspect and about_rates(text):
        for item in reversed(history):
            if item.role != "user":
                continue
            previous = normalized(item.content)
            country = canonical_kb_country(previous.rstrip("?!.,"))
            if not country and TRAVEL.search(previous):
                countries = kb_countries_in(previous)
                country = next(iter(countries)) if len(countries) == 1 else None
            if country or not about_rates(previous):
                break
    if not country and not has_trip:
        return None
    return _subscriber_request("roaming", Intent.ROAMING, destination=country, aspect=aspect)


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
        r"соедините.*оператор|передайте.*оператор|нужен оператор"
        r"|^\s*(?:оператор|специалист)[\s!?.]*$",
        text, re.I,
    )) and not re.search(r"\bне\s+(?:надо|нужно|передава\w*|соединя\w*)\b", text, re.I)
    if operator_requested:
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
        elif previous := next((item.content for item in reversed(msg.history) if item.role == "user"), ""):
            if REFUND.search(normalized(previous)):
                question = previous
                summary = "Абонент просит уточнить возможность возврата платежа. " + summary
            elif TRANSFER.search(normalized(previous)):
                question = previous
                summary = "Абонент просит уточнить возможность переноса номера. " + summary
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
    clean = normalized(text)
    trip = _legacy_trip(clean, msg.history)
    recent_user = next((item.content for item in reversed(msg.history) if item.role == "user"), "")
    price_followup = re.fullmatch(
        r"\s*(?:а\s+|и\s+)?(?:сколько\s+(?:(?:он|она|оно|это)\s+)?сто\w*|"
        r"(?:какая|сколько)\s+(?:его|её|ее|у него|у неё|у нее)\s+(?:цена|стоимость|абонплата))\s*[?!.]*",
        text, re.I,
    )
    if price_followup and trip is None:
        earlier_topic = next((item.content for item in reversed(msg.history)
                              if item.role == "user" and not re.fullmatch(price_followup.re, item.content)), "")
        if re.search(r"\bтариф\w*", earlier_topic, re.I):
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
    if CHARGE_REF.fullmatch(normalized(recent_user)) and re.fullmatch(
        r"(?:(?:а|и)\s+)?(?:за что|когда|почему|сколько)[?!.,]*", clean,
    ):
        classify_text = recent_user
    connection_detail = connection_question and bool(re.fullmatch(
        r"\s*(?:(?:со\s+)?вчера|сегодня|с\s+утра|(?:только\s+)?(?:входящие|исходящие)"
        r"(?:\s+звонки)?)[\s!?.]*",
        text, re.I,
    ))
    if msg.topic is None and (connection_unresolved or connection_detail):
        result = Classification(Scope.MOTIV, (Intent.NO_CONNECTION,))
    else:
        result = await classifier.classify(classify_text, [item.model_dump() for item in msg.history], msg.topic)
    refund, transfer = REFUND.search(clean), TRANSFER.search(clean)
    service_list = bool(SERVICE_LIST.search(clean))
    if result.scope is Scope.OFF_TOPIC and not (trip or refund or transfer or service_list):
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

    sent = False
    if refund or transfer or apn_failed or re.search(r"\b(?:apn|точк\w* доступа)\b.*\bне помогл\w*\b", clean):
        explanation = REFUND_EXPLANATION if refund else (
            "Перенос номера проверяет оператор. Передать обращение?" if transfer else
            "Проверка настроек APN не помогла. Передать обращение оператору?"
        )
        yield message(explanation, [operator_button()], outcome="needs_input")
        sent = True
    if re.fullmatch(r"пополнить(?: баланс)?", clean):
        yield message("Выберите сумму пополнения. Оплату вы подтвердите на следующем шаге.",
                      [{"kind": "topup", "label": "Выбрать сумму"}])
        return
    plan = plan_reads(result, text)
    service = next((intent for intent in result.intents if intent in {
        Intent.ACTIVATE_SERVICE, Intent.DEACTIVATE_SERVICE,
    }), None) if SERVICE_ACTION.search(normalized(classify_text)) else None
    trip_details = bool(trip and trip.slots.destination and trip.slots.aspect)
    if trip and not trip_details:
        yield message("В какую страну вы едете?" if not trip.slots.destination else
                      "Что хотите узнать о роуминге: о звонках, интернете или SMS?", outcome="needs_input")
        sent = True
    knowledge = tuple(topic for topic in plan.knowledge
                      if topic != KnowledgeTopic.ROAMING or not (trip or service))
    needs_profile = plan.profile or service or service_list or trip_details
    if not needs_profile and not knowledge:
        if sent:
            return
        yield {"type": "message", "text": CLARIFY, "outcome": "needs_input"}
        return

    async with open_stand_reads(STAND_URL, bearer) as stand:
        now = datetime.now(timezone.utc)
        if needs_profile:
            yield {"type": "status", "label": "Проверяю данные текущего номера"}
            profile = await stand.read_profile()
            if service or service_list:
                # The text provides the requested operation. The profile supplies the product, price and eligibility.
                request = _subscriber_request("services", service, service_name=service_name(normalized(classify_text))
                                              if service else None)
                for event in collect_profile_evidence(request, TurnContext(), profile=profile, now=now).events:
                    yield event
                    sent = True
            internet = bool({Intent.INTERNET_DOWN, Intent.SLOW_INTERNET}.intersection(result.intents))
            if internet:
                from_events, diagnosis = internet_events(profile, slow=Intent.SLOW_INTERNET in result.intents)
                for event in from_events:
                    yield event
                sent = True
                if diagnosis.cause == 8 and Intent.SLOW_INTERNET not in result.intents and KnowledgeTopic.APN not in plan.knowledge:
                    yield message(_kb_answer(await stand.search_kb(KnowledgeTopic.APN), KnowledgeTopic.APN))
            if Intent.DISPUTE_CHARGE in result.intents:
                for event in charge_events(profile, classify_text):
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
            rows = _profile_rows(profile, result.intents, this_month=charge_month(clean) == "current")
            if rows:
                yield {"type": "card", "title": "Данные по вашему номеру", "rows": rows}
                sent = True
        if trip_details:
            yield {"type": "status", "label": "Проверяю условия роуминга"}
            trip_understanding = Understanding(scope="motiv", act="new_request", requests=[trip])
            roaming = await collect_knowledge(trip_understanding, TurnContext(), stand=stand, now=now)
            if roaming.facts:
                yield card(f"Роуминг — {trip.slots.destination}", [
                    {"label": fact.label, "value": fact.display_value} for fact in roaming.facts
                ])
            else:
                subject = {"calls": "звонков", "internet": "интернета", "sms": "SMS"}[trip.slots.aspect]
                yield message(f"Не удалось подтвердить стоимость {subject} для страны {trip.slots.destination}. "
                              "Условия услуги на вашем номере можно проверить отдельно.")
            for event in collect_profile_evidence(trip, TurnContext(), profile=profile, now=now).events:
                yield event
            sent = True
        for topic in knowledge:
            yield {"type": "status", "label": "Ищу инструкцию в базе знаний"}
            articles = await stand.search_kb(topic)
            yield message("Укажите страну, чтобы проверить условия роуминга." if topic == KnowledgeTopic.ROAMING
                          else _kb_answer(articles, topic))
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


def _production_dialog_ports() -> DialogPorts:
    if __package__:
        from .chat_evidence import collect_evidence
    else:
        from chat_evidence import collect_evidence
    composer_module = f"{__package__}.answer_composer" if __package__ else "answer_composer"
    try:
        compose_answer = import_module(composer_module).compose_answer
    except ModuleNotFoundError as exc:
        if exc.name != composer_module:
            raise
        compose_answer = None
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
        turn = TurnInput(text=user_text, menu_topic=body.topic, context=context)
        ports = request.app.state.dialog_ports or _production_dialog_ports()
        read_stand = request.app.state.dialog_reads or open_stand_reads
        result = await run_turn(
            turn, ports=ports,
            open_reads=lambda: read_stand(STAND_URL, authorization),
            trusted_context=conversation_id is not None,
            authenticated_session=session is not None,
        )

    if conversation_id is not None:
        answer = clean_saved_answer("\n\n".join(filter(None, map(_answer_text, result.events))))
        history = [*context.history, ContextMessage(role="user", content=user_text[:500])]
        if assistant := clean_history_message("assistant", answer, user_text):
            history.append(assistant)
        updated = result.context.model_copy(update={"history": history[-8:]})
        command = SaveTurn(
            owner_id=session.owner_id, conversation_id=conversation_id, revision=context.revision,
            user_text=user_text, assistant_text=answer, response_id=response_id,
            outcome=result.outcome, context=clean_context(updated),
        )
        if not await request.app.state.conversations.append_dialog_turn(command):
            yield sse({"type": "error", "text": "Диалог уже изменился. Отправьте сообщение ещё раз."})
            return

    for event in result.events:
        yield sse(event)
    if conversation_id is not None:
        yield sse({"type": "completion", "response_id": response_id,
                   "conversation_id": conversation_id, "outcome": result.outcome,
                   "feedback_eligible": result.outcome == "answered"})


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

    context = None
    if request.app.state.dialog_v2:
        if conversation_id is not None:
            load_context = getattr(repo, "load_context", None)
            if load_context is None:
                raise HTTPException(status_code=503, detail="Новый режим чата пока недоступен.")
            context = await load_context(session.owner_id, conversation_id)
            if context is None:
                raise HTTPException(status_code=404, detail="Диалог не найден")
        else:
            history = []
            # Mask full client messages before imposing the model's shorter history limit.
            raw_history = body.history[-9:]
            for index in range(max(0, len(raw_history) - 8), len(raw_history)):
                item = raw_history[index]
                previous = raw_history[index - 1].content if index else ""
                if cleaned := clean_history_message(item.role, item.content, previous):
                    history.append(cleaned)
            context = TurnContext(history=history)
    elif conversation_id is not None:
        detail = await repo.get(session.owner_id, conversation_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Диалог не найден")
        body = body.model_copy(update={"history": [
            HistoryItem(role=item.role, content=item.content[:1000])
            for item in detail.messages[-20:]
        ]})

    async def stream():
        answers = []
        response_id = secrets.token_hex(16)
        outcome = "answered"
        try:
            if context is not None:
                async for event in _dialog_stream(body, request, authorization, session, context, response_id):
                    yield event
                return
            async for event in handle(body, authorization):
                if event["type"] in {"handoff", "error"}:
                    outcome = event["type"]
                elif outcome == "answered" and event.get("outcome"):
                    outcome = event["outcome"]
                if conversation_id is not None:
                    text = _answer_text(event)
                    if text:
                        answers.append(text)
                yield sse(event)
            if conversation_id is not None and answers:
                saved = await repo.append_turn(
                    session.owner_id, conversation_id, _input_text(body), "\n\n".join(answers)[:4000],
                    response_id=response_id, outcome=outcome,
                )
                if not saved:
                    raise RuntimeError("Answer could not be persisted")
                yield sse({"type": "completion", "response_id": response_id,
                           "conversation_id": conversation_id, "outcome": outcome,
                           "feedback_eligible": outcome == "answered"})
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


@router.get("/health")
def health():
    return {"ok": True}


def create_app(
    stand: StandClient | None = None,
    db: Database | None = None,
    cookie_secure: bool | None = None,
    *,
    dialog_ports: DialogPorts | None = None,
    dialog_reads=None,
) -> FastAPI:
    app = FastAPI(title="Агент МОТИВ")
    app.add_middleware(
        CORSMiddleware, allow_origins=ORIGINS, allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Session-Id"],
    )
    app.add_exception_handler(RequestValidationError, invalid_chat_input)
    db = db or Database(os.getenv("DATABASE_PATH", "agent.db"))
    stand_verify = os.getenv("STAND_VERIFY", "").strip()
    stand = stand or StandClient(
        base_url=_validate_base_url(STAND_URL),
        client_id=os.getenv("CLIENT_ID", ""),
        client_secret=os.getenv("CLIENT_SECRET", ""),
        verify=stand_verify or True,
    )
    app.state.db = db
    app.state.stand = stand
    app.state.session_service = SessionService(SessionStore(db), stand)
    app.state.conversations = conversations.SqliteConversationRepository(db)
    app.state.feedback = feedback.SqliteFeedbackRepository(db)
    app.state.dialog_ports = dialog_ports
    app.state.dialog_reads = dialog_reads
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
