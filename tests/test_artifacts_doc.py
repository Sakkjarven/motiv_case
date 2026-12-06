"""Regression scenarios from «Артефакты.docx» and the subscriber screenshots.

The comprehension model is stubbed with the exact raw GigaChat payloads that were
captured for the problem turns.  Evidence is collected through the real adapter
with a fake read-only stand, so repeated cards are produced by the same code path
as in production.
"""

import json
from contextlib import asynccontextmanager

import pytest

from agent.answer_composer import compose_answer
from agent.chat_evidence import collect_evidence
from agent.dialog_contracts import (
    ArticleExcerpt,
    EvidenceBundle,
    Pending,
    TurnContext,
    TurnInput,
)
from agent.dialog_turn import DialogPorts, run_turn
from agent.model_client import Completion, ModelError


PROBLEM_NONE = "Проблем нет. просто хочу удостовериться что все в порядке"
NETWORK_QUESTION = "Есть ли у меня проблемы с сетью?"
INCOMING_CALLS = "НУ звонки не приходят"
INCOMING_AGAIN = "да не приходят"
TODAY_OUTDOORS = "Сегодня, загородом"
YOUTUBE = "Привет, ютуб не работает. в чем беда?"
TARIFF_FOLLOWUP = "Спасибо. Щас тариф активировался?"
REMAINING = "а по остаткам все в порядке?"
SIM_ACTIVATED = "Я активировал симкарты"

EMPTY_REQUEST = '{"scope":"motiv","act":"new_request","requests":[]}'

# Exact raw answers captured from GigaChat-3-Ultra.  Null slots may be omitted.
RAW_RESPONSES = {
    YOUTUBE: (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"internet",'
        '"intent":"internet_down","refers_to":null,"slots":{"aspect":"internet",'
        '"symptom":"internet_down"},"needs_articles":false}]}'
    ),
    TARIFF_FOLLOWUP: (
        '{"scope":"motiv","act":"followup","requests":[{"topic":"tariff",'
        '"intent":"tariff_info","refers_to":null,"slots":{"aspect":"tariff"},'
        '"needs_articles":false}]}'
    ),
    PROBLEM_NONE: '{"scope":"motiv","act":"social","requests":[]}',
    NETWORK_QUESTION: (
        '{"scope":"motiv","act":"clarify_answer","requests":[{"topic":"connection",'
        '"intent":"no_connection","refers_to":null,"slots":{},"needs_articles":false}]}'
    ),
    INCOMING_CALLS: (
        '{"scope":"motiv","act":"clarify_answer","requests":[{"topic":"calls",'
        '"intent":"no_connection","refers_to":null,"slots":{"symptom":"incoming",'
        '"aspect":"calls"},"needs_articles":false}]}'
    ),
    INCOMING_AGAIN: (
        '{"scope":"motiv","act":"clarify_answer","requests":[{"topic":"calls",'
        '"intent":"no_connection","refers_to":null,"slots":{"symptom":"incoming",'
        '"aspect":"calls"},"needs_articles":false}]}'
    ),
    TODAY_OUTDOORS: (
        '{"scope":"motiv","act":"clarify_answer","requests":[{"topic":"connection",'
        '"intent":"no_connection","refers_to":null,"slots":{"day":"today",'
        '"symptom":"no_network","call_location":"outdoors"},"needs_articles":false}]}'
    ),
    REMAINING: (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"internet",'
        '"intent":"package_limit","refers_to":null,"slots":{"package_exhausted":false},'
        '"needs_articles":false}]}'
    ),
    SIM_ACTIVATED: (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"internet",'
        '"intent":"package_limit","refers_to":null,"slots":{"package_exhausted":false},'
        '"needs_articles":false}]}'
    ),
    # Replies that have no captured payload get the same shape the model returns
    # for the equivalent menu/free-text turn.
    "привет чо за хуйня не могу звонить": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"calls",'
        '"intent":"no_connection","refers_to":null,"slots":{"aspect":"calls"},'
        '"needs_articles":false}]}'
    ),
    "из дома пытаюсь позвонить проблемы сегодня начались": (
        '{"scope":"motiv","act":"clarify_answer","requests":[{"topic":"calls",'
        '"intent":"no_connection","refers_to":null,"slots":{"day":"today",'
        '"call_location":"home","aspect":"calls"},"needs_articles":false}]}'
    ),
    "у меня с баликом все в порядке?": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"balance",'
        '"intent":"balance","refers_to":null,"slots":{},"needs_articles":false}]}'
    ),
    "Списания все по расписанию?": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"charges",'
        '"intent":"charge_date","refers_to":null,"slots":{"charge_scope":"scheduled"},'
        '"needs_articles":false}]}'
    ),
    "как закинуть деньги на баланс": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"payment",'
        '"intent":null,"refers_to":null,"slots":{"payment_goal":"choose_amount"},'
        '"needs_articles":false}]}'
    ),
    "Блять че у меня за подписки? Деньги списываются": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"services",'
        '"intent":null,"refers_to":null,"slots":{"service_view":"paid_subscriptions"},'
        '"needs_articles":false},{"topic":"charges","intent":"dispute_charge",'
        '"refers_to":null,"slots":{"charge_scope":"paid_subscriptions"},"needs_articles":false}]}'
    ),
    "Нет сети": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"connection",'
        '"intent":"no_connection","refers_to":null,"slots":{"symptom":"no_network"},'
        '"needs_articles":false}]}'
    ),
    "А хули инета нет": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"internet",'
        '"intent":"internet_down","refers_to":null,"slots":{"symptom":"internet_down"},'
        '"needs_articles":false}]}'
    ),
    "Закончились гигабайты": (
        '{"scope":"motiv","act":"new_request","requests":[{"topic":"internet",'
        '"intent":"package_limit","refers_to":null,"slots":{"package_exhausted":true},'
        '"needs_articles":false}]}'
    ),
    "Оплатить абонплату": (
        '{"scope":"motiv","act":"clarify_answer","requests":[{"topic":"payment",'
        '"intent":null,"refers_to":null,"slots":{"payment_goal":"calculate_amount"},'
        '"needs_articles":false}]}'
    ),
    "а как списать": EMPTY_REQUEST,
    "Столица Тайваня": '{"scope":"off_topic","act":"off_topic","requests":[]}',
    "Чем ты можешь помочь по Мотиву?": '{"scope":"motiv","act":"social","requests":[]}',
    "не": EMPTY_REQUEST,
    "больше нет вопросов, спасибо": '{"scope":"motiv","act":"social","requests":[]}',
}


class StubModel:
    """Deterministic comprehension model; answer composition deliberately degrades.

    Every turn must be explainable by the server fallback.  This keeps the
    assertions about facts, cards and routing independent from the phrasing
    model.
    """

    def __init__(self, responses=None):
        self.responses = {**RAW_RESPONSES, **(responses or {})}
        self.understanding_calls = []
        self.unmapped = []

    async def __call__(self, messages, *, timeout, temperature, max_tokens):
        try:
            payload = json.loads(messages[1]["content"])
        except (KeyError, TypeError, ValueError):
            payload = None
        if not isinstance(payload, dict) or "allowed_intents" not in payload:
            raise ModelError("unavailable", "Fixture: answer composer is disabled")
        text = payload["text"]
        self.understanding_calls.append(text)
        raw = self.responses.get(text)
        if raw is None:
            self.unmapped.append(text)
            raw = EMPTY_REQUEST
        return Completion(raw, "fixture", 0, None)


class Stand:
    def __init__(self, profile, articles=()):
        self.profile = profile
        self.articles = articles
        self.profile_reads = 0
        self.kb_queries = []

    async def read_profile(self):
        self.profile_reads += 1
        return self.profile

    async def search_evidence_kb(self, query):
        self.kb_queries.append(query)
        return list(self.articles)


def offer(service_id, price, name):
    return {
        "id": service_id,
        "price_rub": price,
        "name": name,
        "period": "Разово",
        "conditions": "Условия услуги",
        "is_active": False,
        "can_activate": True,
        "can_deactivate": False,
    }


def subscriber_profile(*, balance="120.00", volume=0, offers=(), status_id=3):
    roaming = {"tariff": {"constructor": {"abon": "313"}}, "charge_date": "2099-12-20"}
    if status_id is not None:
        roaming["status_id"] = status_id
    return {
        "owner": {"full_name": "PRIVATE-OWNER", "subscriber_number": "89999999999"},
        "billing": {
            "balance": [{"sum": balance}],
            "resourcePack": [{"unit_name": "ГБ", "volume": volume}],
            "services": {
                "service": [{"id": 1244, "is_blocked": False}, {"id": 1, "is_blocked": False}],
                "ownTariffService": [],
            },
        },
        "roaming": roaming,
        "regional_restriction": False,
        "payment_limit": {"left_rub": 1000},
        "available_services": list(offers),
        "detalization": {"operations": [
            {"type": "fee", "date": "2026-12-06T00:02:00", "price": 50},
        ]},
    }


class Dialog:
    """Dialog loop mirroring tests/test_stopcode_dialog.py, with an injected model."""

    def __init__(self, *, model=None, profile=None, articles=(), collector=None,
                 context=None):
        self.context = context or TurnContext()
        self.model = model or StubModel()
        self.collector = collector
        self.stand = Stand(profile if profile is not None else subscriber_profile(), articles)
        self.reads = []
        self.results = []

    async def say(self, text, **fields):
        @asynccontextmanager
        async def open_reads():
            yield self.stand

        async def collect(understanding, context, *, stand, now):
            self.reads.append(understanding.requests)
            if self.collector is not None:
                return self.collector(understanding.requests, now)
            return await collect_evidence(understanding, context, stand=stand, now=now)

        result = await run_turn(
            TurnInput(text=text, context=self.context, **fields),
            ports=DialogPorts(self.model, collect, compose_answer),
            open_reads=open_reads,
            trusted_context=True,
        )
        self.context = result.context
        self.results.append(result)
        return result


def message_text(result):
    message = next(event for event in result.events if event["type"] == "message")
    return message["text"]


def cards(result):
    return [event for event in result.events if event["type"] == "card"]


def card_signatures(result):
    return {
        (event["title"], tuple((row.get("label"), row.get("value")) for row in event.get("rows", ())))
        for event in cards(result)
    }


def buttons(result):
    return [button for event in result.events for button in event.get("buttons", ())]


def assert_no_adjacent_duplicate_cards(results):
    previous = set()
    for index, result in enumerate(results, 1):
        current = card_signatures(result)
        duplicates = previous & current
        assert not duplicates, (
            f"turn {index} repeated the card from the previous turn: {sorted(duplicates)}"
        )
        previous = current


@pytest.mark.asyncio
async def test_wellbeing_confirmation_is_social_not_a_greeting_stub():
    dialog = Dialog()
    result = await dialog.say(PROBLEM_NONE)
    text = message_text(result)

    assert result.outcome == "answered"
    assert "Я ассистент поддержки МОТИВ" not in text
    assert "порядк" in text.casefold() or "отлично" in text.casefold()
    assert dialog.reads == []
    assert dialog.context.focus is None
    assert dialog.context.pending is None


@pytest.mark.asyncio
async def test_network_question_asks_the_symptom_exactly_once():
    dialog = Dialog()
    result = await dialog.say(NETWORK_QUESTION)
    text = message_text(result)

    assert result.outcome == "needs_input"
    assert text.casefold().count("нет сети") == 1
    assert "исходящие" in text.casefold()
    assert "входящие" in text.casefold()
    assert dialog.context.pending.kind == "symptom"
    assert dialog.context.focus.topic == "connection"
    assert dialog.reads == []


@pytest.mark.asyncio
async def test_incoming_calls_are_saved_immediately_and_symptom_is_not_asked_again():
    dialog = Dialog()
    await dialog.say(NETWORK_QUESTION)
    result = await dialog.say(INCOMING_CALLS)
    text = message_text(result)

    assert dialog.context.focus.topic == "calls"
    assert dialog.context.focus.slots.symptom == "incoming"
    assert dialog.context.focus.slots.aspect == "calls"
    assert "нет сети, не проходят исходящие" not in text
    assert "Что происходит" not in text
    assert "когда" in text.casefold() or "где" in text.casefold()
    assert result.outcome == "needs_input"


@pytest.mark.asyncio
async def test_repeated_incoming_reply_offers_an_operator_without_transferring():
    dialog = Dialog()
    await dialog.say(NETWORK_QUESTION)
    await dialog.say(INCOMING_CALLS)
    result = await dialog.say(INCOMING_AGAIN)
    text = message_text(result)

    assert dialog.context.focus.slots.symptom == "incoming"
    assert "нет сети, не проходят исходящие" not in text
    assert "Что происходит" not in text
    assert "оператор" in text.casefold()
    assert dialog.context.pending.kind == "operator_confirmation"
    assert not any(event["type"] == "handoff" for event in result.events)
    assert result.outcome == "needs_input"


@pytest.mark.asyncio
async def test_day_and_outdoor_location_survive_and_where_is_not_asked_again():
    dialog = Dialog()
    await dialog.say(NETWORK_QUESTION)
    await dialog.say(INCOMING_CALLS)
    await dialog.say(INCOMING_AGAIN)
    result = await dialog.say(TODAY_OUTDOORS)
    text = message_text(result)

    assert dialog.context.focus.slots.day == "today"
    assert dialog.context.focus.slots.call_location == "outdoors"
    assert "Где возникает проблема" not in text
    assert "Когда началась проблема" not in text
    assert "нет сети, не проходят исходящие" not in text
    assert result.outcome != "error"


@pytest.mark.asyncio
async def test_calls_scenario_does_not_repeat_the_connection_card():
    dialog = Dialog()
    results = [
        await dialog.say(NETWORK_QUESTION),
        await dialog.say(INCOMING_CALLS),
        await dialog.say(INCOMING_AGAIN),
        await dialog.say(TODAY_OUTDOORS),
    ]

    assert_no_adjacent_duplicate_cards(results)


@pytest.mark.asyncio
async def test_youtube_question_gets_internet_diagnosis_not_degraded_error():
    dialog = Dialog()
    result = await dialog.say(YOUTUBE)
    text = message_text(result)

    assert result.outcome != "error"
    assert "Не удалось разобрать запрос" not in text
    assert "сервис понимания" not in text.casefold()
    assert dialog.context.focus.topic == "internet"
    assert dialog.context.focus.slots.symptom == "internet_down"
    assert any(event["title"] == "Проверка интернета" for event in cards(result))
    assert dialog.model.understanding_calls == [YOUTUBE]


@pytest.mark.asyncio
async def test_tariff_followup_after_thanks_is_answered_not_degraded():
    dialog = Dialog()
    result = await dialog.say(TARIFF_FOLLOWUP)
    text = message_text(result)

    assert result.outcome != "error"
    assert "Не удалось разобрать запрос" not in text
    assert "сервис понимания" not in text.casefold()
    assert dialog.context.focus.topic == "tariff"
    assert "тариф" in text.casefold() or "абонплат" in text.casefold() or any(
        "тариф" in event["title"].casefold() or any(
            "абонплат" in str(row.get("label", "")).casefold() for row in event.get("rows", ())
        )
        for event in cards(result)
    )


@pytest.mark.asyncio
async def test_remaining_balance_card_is_not_repeated_after_sim_activation():
    dialog = Dialog()
    before = await dialog.say(REMAINING)
    after = await dialog.say(SIM_ACTIVATED)

    assert before.outcome == "answered"
    assert dialog.context.focus is not None, "запрос об остатках не должен превращаться в social"
    assert dialog.context.focus.topic == "internet"
    assert cards(before)
    assert_no_adjacent_duplicate_cards([before, after])


@pytest.mark.asyncio
async def test_call_time_and_place_from_one_reply_remove_both_questions():
    dialog = Dialog()
    first = await dialog.say("привет чо за хуйня не могу звонить")
    assert first.outcome == "needs_input"
    assert dialog.context.pending.kind == "symptom"

    result = await dialog.say("из дома пытаюсь позвонить проблемы сегодня начались")
    text = message_text(result)

    assert dialog.context.focus.slots.day == "today"
    assert dialog.context.focus.slots.call_location == "home"
    assert "Что происходит" not in text
    assert "Когда началась проблема" not in text
    assert "Где возникает проблема" not in text
    assert result.outcome != "error"


@pytest.mark.asyncio
async def test_negative_balance_offers_topup_before_airplane_mode_advice():
    dialog = Dialog(profile=subscriber_profile(balance="-87.50"))
    result = await dialog.say("Нет сети")
    text = message_text(result)

    assert "авиарежим" not in text.casefold()
    assert "пополн" in text.casefold() or any(
        button.get("kind") == "topup" for button in buttons(result)
    )
    assert dialog.context.focus.topic == "connection"
    assert result.outcome != "error"


@pytest.mark.asyncio
async def test_balance_slang_is_checked_instead_of_generic_clarification():
    dialog = Dialog()
    result = await dialog.say("у меня с баликом все в порядке?")
    text = message_text(result)

    assert "Уточните, что проверить" not in text
    assert dialog.context.focus is not None, "вопрос про баланс не должен превращаться в social"
    assert dialog.context.focus.topic == "balance"
    assert "баланс" in text.casefold() or any(
        "баланс" in str(row.get("label", "")).casefold()
        for event in cards(result) for row in event.get("rows", ())
    )


@pytest.mark.asyncio
async def test_scheduled_charges_question_returns_schedule_not_clarification():
    dialog = Dialog()
    result = await dialog.say("Списания все по расписанию?")
    text = message_text(result)

    assert "Уточните, что проверить" not in text
    assert dialog.context.focus.topic == "charges"
    assert "списан" in text.casefold() or any(
        "списан" in str(row.get("label", "")).casefold()
        for event in cards(result) for row in event.get("rows", ())
    )


@pytest.mark.asyncio
async def test_free_text_topup_returns_payment_card_and_goal():
    dialog = Dialog()
    result = await dialog.say("как закинуть деньги на баланс")
    text = message_text(result)

    assert dialog.context.focus.topic == "payment"
    assert dialog.context.focus.slots.payment_goal == "choose_amount"
    assert any(event["title"] == "Пополнение баланса" for event in cards(result))
    assert any(button.get("kind") == "topup" for button in buttons(result))
    assert "Я могу помочь с услугами МОТИВ" not in text


@pytest.mark.asyncio
async def test_ambiguous_charge_asks_payment_goal_once_then_uses_it():
    dialog = Dialog()
    first = await dialog.say("а как списать")
    first_text = message_text(first)

    assert first.outcome == "needs_input"
    assert dialog.context.pending.kind == "payment_goal"
    assert "оплатить абонплату" in first_text.casefold()
    assert "за что" in first_text.casefold()

    second = await dialog.say("Оплатить абонплату")
    second_text = message_text(second)

    assert dialog.context.focus.topic == "payment"
    assert dialog.context.focus.slots.payment_goal == "calculate_amount"
    assert "193,01" in second_text or any(
        "193,01" in str(row.get("value", "")) for event in cards(second) for row in event.get("rows", ())
    )
    assert dialog.context.pending is None


@pytest.mark.asyncio
async def test_exhausted_package_returns_diagnosis_and_confirmed_service_actions():
    profile = subscriber_profile(
        balance="540.00",
        volume=0,
        status_id=None,
        offers=[
            offer(1740, 230, "Пакет интернета 3 ГБ"),
            offer(1249, 450, "Досрочная перезагрузка тарифа"),
        ],
    )
    dialog = Dialog(profile=profile)
    result = await dialog.say("Закончились гигабайты")
    text = message_text(result)
    service_buttons = [button for button in buttons(result) if button.get("kind") == "service"]

    assert result.outcome == "answered"
    assert "Не удалось подтвердить ответ" not in text
    assert any(event["title"] == "Проверка интернета" for event in cards(result))
    assert {button.get("service_id") for button in service_buttons} == {1740, 1249}
    assert all(button.get("label") for button in service_buttons)


@pytest.mark.asyncio
async def test_free_text_subscriptions_are_routed_without_generic_clarification():
    dialog = Dialog()
    result = await dialog.say("Блять че у меня за подписки? Деньги списываются")
    text = message_text(result)

    assert result.outcome != "error"
    assert dialog.context.focus is not None
    assert dialog.context.focus.topic == "services"
    assert dialog.context.focus.slots.service_view == "paid_subscriptions"
    assert "Уточните, что проверить" not in text
    assert "Я могу помочь только с вопросами" not in text


@pytest.mark.asyncio
async def test_capabilities_question_closes_the_previous_whitelist_topic():
    dialog = Dialog()
    off_topic = await dialog.say("Столица Тайваня")
    assert off_topic.outcome == "off_topic"

    internet = await dialog.say("А хули инета нет")
    assert dialog.context.focus.topic == "internet"

    capabilities = await dialog.say("Чем ты можешь помочь по Мотиву?")
    text = message_text(capabilities)

    assert dialog.context.focus is None
    assert "баланс" in text.casefold()
    assert "тариф" in text.casefold()
    assert "белый список" not in text.casefold()
    assert capabilities.outcome == "answered"


@pytest.mark.asyncio
async def test_thanks_closes_operator_offer_without_repeating_the_question():
    context = TurnContext(
        pending=Pending(
            id="operator_offer",
            kind="operator_confirmation",
            question="Что именно происходит? Передать обращение оператору?",
        )
    )
    dialog = Dialog(context=context)
    result = await dialog.say("больше нет вопросов, спасибо")
    text = message_text(result)

    assert result.outcome == "answered"
    assert "Что именно происходит" not in text
    assert "передать обращение" not in text.casefold()
    assert "пожалуйста" in text.casefold()
    assert dialog.context.pending is None


@pytest.mark.asyncio
async def test_declining_operator_offer_does_not_emit_handoff():
    context = TurnContext(
        pending=Pending(
            id="operator_offer",
            kind="operator_confirmation",
            question="Передать обращение оператору?",
        )
    )
    dialog = Dialog(context=context)
    result = await dialog.say("не")

    assert result.outcome == "answered"
    assert all(event["type"] != "handoff" for event in result.events)
    assert dialog.context.pending is None


@pytest.mark.asyncio
async def test_apn_and_tethering_actions_are_distinct_and_supported():
    def collector(requests, _now):
        slots = requests[0].slots
        if slots.device_topic == "apn":
            return EvidenceBundle(articles=[ArticleExcerpt(
                article_id="apn", title="Настройки APN", excerpt="Откройте настройки точки доступа.",
            )])
        return EvidenceBundle(articles=[ArticleExcerpt(
            article_id="tethering", title="Режим модема", excerpt="Включите режим модема.",
        )])

    dialog = Dialog(collector=collector)
    apn = await dialog.say("Настроить интернет", action_id="apn")
    assert "Откройте настройки точки доступа." in message_text(apn)
    assert dialog.context.pending.kind == "apn_result"

    tethering = await dialog.say("Настроить раздачу", action_id="tethering")
    assert "Включите режим модема." in message_text(tethering)
    assert dialog.context.pending is None
    assert "Не удалось подтвердить ответ" not in message_text(tethering)
