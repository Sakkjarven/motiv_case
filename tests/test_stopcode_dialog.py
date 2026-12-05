import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from json import dumps

import pytest

from agent.answer_composer import compose_answer
from agent.dialog_contracts import ArticleExcerpt, Check, EvidenceBundle, Fact, NextStep, TurnContext, TurnInput
from agent.dialog_turn import DialogPorts, run_turn, understand
from agent.intent_classifier import Intent
from agent.model_client import Completion


@pytest.fixture
def chat():
    class Chat:
        def __init__(self):
            self.context = TurnContext()
            self.evidence = EvidenceBundle()
            self.requests = []
            self.completions = []

        async def model(self, _messages, **_kwargs):
            self.completions.append(True)
            return Completion("invalid JSON", "fixture", 0, None)

        async def collect(self, understanding, _context, **_kwargs):
            self.requests.append(understanding.requests)
            return self.evidence

        @asynccontextmanager
        async def reads(self):
            yield None

        async def send(self, text, **fields):
            start = len(self.completions)
            result = await run_turn(
                TurnInput(text=text, context=self.context, **fields),
                ports=DialogPorts(self.model, self.collect, compose_answer), open_reads=self.reads,
                trusted_context=True,
            )
            assert len(self.completions) - start <= 2
            self.context = result.context
            return result

    return Chat()


def fact(id_, kind, label, value, subject=None):
    return Fact(id=id_, kind=kind, label=label, display_value=value, source="profile",
                as_of=datetime.now(timezone.utc), subject_ref=subject)


def reply_text(result):
    return result.events[0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, topic, intent, subtype", [
    ("А хули инета нет", "internet", Intent.INTERNET_DOWN, {}),
    ("привет, балик", "balance", Intent.BALANCE, {}),
    ("балааанс", "balance", Intent.BALANCE, {}),
    ("какая абон плата", "tariff", Intent.TARIFF_INFO, {}),
    ("сколько стоит мой тариф?", "tariff", Intent.TARIFF_INFO, {}),
    ("списания по расписанию", "charges", Intent.CHARGE_DATE, {}),
    ("Покажи предпоследнее платное списание", "charges", Intent.DISPUTE_CHARGE, {"charge_ordinal": "previous"}),
    ("Были ли вчера списания?", "charges", Intent.DISPUTE_CHARGE, {"day": "yesterday"}),
    ("За что списали вчера?", "charges", Intent.DISPUTE_CHARGE, {"day": "yesterday"}),
    ("подписки", "services", None, {"service_view": "paid_subscriptions"}),
    ("какие услуги у меня есть?", "services", None, {"service_view": "managed"}),
    ("как закинуть деньги?", "payment", None, {"payment_goal": "choose_amount"}),
    ("Добавь интернет", "services", Intent.ACTIVATE_SERVICE, {"service_name": "Пакет интернета"}),
    ("Подключи 3 ГБ", "services", Intent.ACTIVATE_SERVICE, {"service_name": "3 гб"}),
    ("Отключить услугу «Роуминг»", "services", Intent.DEACTIVATE_SERVICE, {"service_name": "роуминг"}),
    ("Закончились гигабайты", "internet", Intent.INTERNET_DOWN, {"package_exhausted": True}),
])
async def test_free_wording_reaches_the_evidence_port(chat, text, topic, intent, subtype):
    await chat.send(text)
    (request,) = chat.requests[-1]
    assert (request.topic, request.intent) == (topic, intent)
    assert all(getattr(request.slots, key) == value for key, value in subtype.items())


@pytest.mark.asyncio
async def test_white_list_survives_followups_but_not_topic_switch(chat):
    boundary = await chat.send("Столица Тайваня")
    assert boundary.outcome == "off_topic"
    assert chat.requests == []
    chat.evidence = EvidenceBundle(missing=["regional_restriction_end"])
    await chat.send("А хули инета нет")
    assert chat.context.focus.slots.device_topic == "white_list"
    timing = await chat.send("Когда заработает?")
    assert "Срок снятия ограничения" in reply_text(timing)
    resource = await chat.send("Когда? RuTube?")
    (request,) = chat.requests[-1]
    assert request.needs_articles
    assert request.slots.device_topic == "white_list" and request.slots.resource == "rutube"
    assert request.slots.symptom is None
    assert "Не удалось подтвердить, доступен ли RuTube" in reply_text(resource)
    assert "Срок снятия ограничения" in reply_text(resource)
    count = len(chat.requests)
    capabilities = await chat.send("Чем ты можешь помочь по Мотиву?")
    assert "Помогу проверить связь" in reply_text(capabilities)
    assert len(chat.requests) == count and chat.context.focus is None


@pytest.mark.asyncio
async def test_mixed_diagnoses_keep_both_topics_and_current_questions(chat):
    chat.evidence = EvidenceBundle(facts=[
        fact("internet_cause", "diagnosis", "Мобильный интернет", "Региональное ограничение", "internet"),
        fact("call_status", "status", "Звонки", "Разрешены", "connection"),
    ])
    mixed = await chat.send("Нет инета и звонков")
    assert [request.topic for request in chat.requests[-1]] == ["internet", "connection"]
    assert {item.topic for item in chat.context.related} == {"internet", "connection"}
    assert {item.subject_ref for item in chat.context.fact_refs} == {"internet", "connection"}
    assert "Региональное ограничение" in reply_text(mixed) and "Разрешены" in reply_text(mixed)
    followup = await chat.send("А что дальше?")
    assert "интернет" in reply_text(followup) and "звонк" in reply_text(followup)
    assert len(chat.requests) == 1


@pytest.mark.asyncio
async def test_mixed_tariff_and_internet_keeps_confirmed_tariff_name_and_cost(chat):
    chat.evidence = EvidenceBundle(facts=[
        fact("diagnosis", "diagnosis", "Мобильный интернет", "Есть ограничения доступа", "internet"),
        fact("tariff", "tariff_name", "Тариф", "Свой тариф Свердловская", "tariff"),
        fact("fee", "subscription_fee", "Абонплата", "313,00 ₽", "tariff"),
    ])
    result = await chat.send("Не работает интернет и хочу узнать свой тариф")
    assert [request.topic for request in chat.requests[-1]] == ["internet", "tariff"]
    assert all(value in reply_text(result) for value in ("ограничения", "Свой тариф Свердловская", "313,00 ₽"))


@pytest.mark.asyncio
async def test_call_followup_records_report_instead_of_repeating_the_question(chat):
    first = await chat.send("Исходящие звонки не проходят")
    assert "Когда и где" in reply_text(first)
    result = await chat.send("Сегодня, из дома")
    (request,) = chat.requests[-1]
    assert request.slots.day == "today" and request.slots.call_location == "home"
    assert "Когда и где" not in reply_text(result)
    assert chat.context.pending.kind == "operator_confirmation"
    assert {item.result for item in chat.context.checks if item.source == "user_report"} == {"сегодня", "дома"}
    refused = await chat.send("Не")
    assert chat.context.pending is None and not any(event["type"] == "handoff" for event in refused.events)
    thanks = await chat.send("Спасибо")
    assert reply_text(thanks).startswith("Пожалуйста")


@pytest.mark.asyncio
async def test_cooling_keeps_three_distinct_paths_and_treats_report_as_unverified(chat):
    chat.evidence = EvidenceBundle(checks=[Check(label="Период охлаждения SIM", result="Действует", source="profile")])
    await chat.send("Мобильный интернет пропал. Что случилось?")
    assert chat.context.pending.kind == "sim_cooldown"
    purchase = await chat.send("Если я сейчас куплю пакет, интернет заработает?")
    assert "Охлаждение SIM снимается отдельной проверкой" in reply_text(purchase)
    assert chat.requests[-1][0].slots.cooldown_check == "package_purchase"
    broken = await chat.send("Ссылка из SMS не открывается. Что мне теперь делать?")
    assert "ссылка для проверки SIM" in reply_text(broken) and "APN" not in reply_text(broken)
    assert chat.requests[-1][0].slots.cooldown_check == "sms_link_unavailable"
    repeated = await chat.send("Я прошёл проверку по SMS, но интернет всё равно не работает. Проверь ещё раз")
    assert chat.requests[-1][0].slots.cooldown_check == "sms_completed"
    assert "По свежим данным охлаждение SIM ещё действует" in reply_text(repeated)
    assert {item.source for item in chat.context.checks} == {"profile", "user_report"}
    chat.evidence = EvidenceBundle(checks=[Check(label="Период охлаждения SIM", result="Нет", source="profile")],
                                   facts=[fact("empty", "allowance", "Остаток", "0 ГБ")])
    refreshed = await chat.send("Прошёл проверку по SMS, проверь ещё раз")
    assert "0 ГБ" in reply_text(refreshed) and "ещё действует" not in reply_text(refreshed)
    assert [item.result for item in chat.context.checks if item.source == "profile"] == ["Нет"]


@pytest.mark.asyncio
async def test_subscription_scope_survives_category_question_and_latest_charge(chat):
    await chat.send("Какие подписки платные, а какие услуги входят в тариф?")
    assert [request.slots.service_view for request in chat.requests[-1]] == ["paid_subscriptions", "tariff_included"]
    subscription = chat.context.focus
    assert subscription.slots.service_view == "paid_subscriptions"
    ref = "charge.0123456789abcdef01234567"
    chat.evidence = EvidenceBundle(facts=[fact("charge_amount", "charge_amount", "Сумма списания", "3,00 ₽", ref)])
    await chat.send("За какую из них было последнее списание?")
    (request,) = chat.requests[-1]
    assert request.refers_to == subscription.id and request.slots.charge_scope == "paid_subscriptions"
    await chat.send("Что это?")
    (request,) = chat.requests[-1]
    assert request.refers_to == ref and request.slots.charge_ordinal is None
    await chat.send("Какие платные подписки у меня подключены?")
    await chat.send("можно новые подклчить")
    assert chat.requests[-1][0].slots.service_view == "available_subscriptions"
    await chat.send("Вы про подписки или другие услуги?")
    assert chat.requests[-1][0].slots.service_view == "available_subscriptions"


@pytest.mark.asyncio
async def test_clarify_subscription_scope_only_when_it_is_missing(chat):
    result = await chat.send("Можно новые подключить?")
    assert chat.requests == [] and "платную подписку или другую услугу" in reply_text(result)
    await chat.send("Да, про платные подписки")
    assert chat.requests[-1][0].slots.service_view == "available_subscriptions"


@pytest.mark.asyncio
async def test_refund_and_disabling_are_two_tasks_and_cancellation_closes_offer(chat):
    chat.evidence = EvidenceBundle(events=[{"type": "message", "text": "Выберите платную подписку для отключения."}])
    both = await chat.send("Верните платёж и отключите подписку")
    refund, action = chat.requests[-1]
    assert refund.slots.payment_goal == "refund" and action.intent == Intent.DEACTIVATE_SERVICE
    assert action.slots.service_view == "paid_subscriptions"
    assert "возврата платежа" in reply_text(both) and "подписку для отключения" in reply_text(both)
    assert not any(event["type"] == "handoff" for event in both.events)
    chat.evidence = EvidenceBundle(next_step=NextStep(kind="offer_service", guidance="Подтвердите отключение."))
    await chat.send("Хочу отключить только мелодию вместо гудка. Обычные звонки оставь")
    (request,) = chat.requests[-1]
    assert request.intent == Intent.DEACTIVATE_SERVICE and request.slots.service_name == "Мелодия вместо гудка"
    assert chat.context.pending.kind == "service_choice"
    cancelled = await chat.send("Передумал, оставь как есть")
    assert "закрыл предложение" in reply_text(cancelled) and chat.context.pending is None
    assert not cancelled.events[0].get("buttons")


@pytest.mark.asyncio
async def test_payment_goal_and_charge_ambiguity(chat):
    await chat.send("Пополнить", action_id="topup")
    (request,) = chat.requests[-1]
    assert request.slots.payment_goal == "choose_amount" and len(chat.completions) == 1
    await chat.send("Рассчитай сумму")
    assert chat.requests[-1][0].slots.payment_goal == "calculate_amount"
    result = await chat.send("Как списать?")
    assert "за что уже списали деньги, или когда спишется абонплата" in reply_text(result)
    assert len(chat.requests) == 2


@pytest.mark.asyncio
async def test_roaming_remembers_destination_when_question_arrives_later(chat):
    trip = await chat.send("Планирую путешествие")
    assert "В какой стране" in reply_text(trip)
    await chat.send("В Турцию")
    await chat.send("А звонки сколько стоят?")
    (request,) = chat.requests[-1]
    assert request.intent == Intent.ROAMING
    assert request.needs_articles and request.slots.destination == "Турция" and request.slots.aspect == "calls"


@pytest.mark.asyncio
async def test_remaining_package_and_exhaustion_use_distinct_requests_and_compact_copy(chat):
    await chat.send("Любая подпись", action_id="package_remaining")
    assert chat.requests[-1][0].slots.package_exhausted is False
    chat.evidence = EvidenceBundle(facts=[fact("diagnosis", "diagnosis", "Причина", "Пакет исчерпан"),
                                          fact("price", "service_price", "Стоимость", "230,00 ₽")],
                                   events=[{"type": "card", "title": "Пакет интернета 3 ГБ",
                                            "rows": [{"label": "Стоимость", "value": "230,00 ₽"}]}])
    result = await chat.send("Любая подпись", action_id="package_exhausted")
    assert chat.requests[-1][0].slots.package_exhausted is True
    assert "Пакет исчерпан" in reply_text(result) and "230,00 ₽" not in reply_text(result)
    assert result.events[1]["title"] == "Пакет интернета 3 ГБ"


@pytest.mark.asyncio
async def test_device_actions_show_verified_instruction_before_waiting_for_result(chat):
    chat.evidence = EvidenceBundle(articles=[
        ArticleExcerpt(article_id="apn", title="Настройки APN", excerpt="Укажите точку доступа APN: inet.ycc.ru."),
        ArticleExcerpt(article_id="modem", title="Раздача интернета", excerpt="Включите режим модема в настройках сети."),
    ])
    apn = await chat.send("Настройка", action_id="apn")
    assert chat.requests[-1][0].slots.device_topic == "apn"
    assert reply_text(apn).index("inet.ycc.ru") < reply_text(apn).index("Сообщите")
    assert chat.context.pending.kind == "apn_result"
    report = await chat.send("Не помогло")
    assert chat.context.pending.kind == "operator_confirmation" and "оператору" in reply_text(report)
    modem = await chat.send("Настройка", action_id="tethering")
    assert chat.requests[-1][0].slots.device_topic == "tethering"
    assert reply_text(modem) == "Включите режим модема в настройках сети."
    assert chat.context.pending is None
    chat.evidence = EvidenceBundle(missing=["kb_unavailable"])
    down = await chat.send("Настройка", action_id="apn")
    assert down.outcome == "error" and "инструкция" in reply_text(down)
    assert chat.context.pending is None


@pytest.mark.asyncio
async def test_model_can_enrich_recognized_dialogue():
    proposed = {
        "scope": "motiv", "act": "new_request", "requests": [
            {"topic": "connection", "intent": "no_connection", "refers_to": None, "needs_articles": False,
             "slots": {"destination": None, "charge_ordinal": None, "day": None, "symptom": "outgoing",
                       "aspect": None, "service_name": None, "step_result": None}},
        ],
    }

    async def model(_messages, **_kwargs):
        return Completion(dumps(proposed), "fixture", 0, None)

    result = await understand(TurnInput(text="Звонки не проходят, когда сам набираю", context=TurnContext()),
                              model=model, deadline=time.monotonic() + 1)
    (request,) = result.requests
    assert request.intent == Intent.NO_CONNECTION and request.slots.symptom == "outgoing"
