import time
from contextlib import asynccontextmanager

import pytest

from agent.answer_composer import compose_answer
from agent.dialog_contracts import ArticleExcerpt, Check, EvidenceBundle, Fact, NextStep, TurnContext, TurnInput
from agent.dialog_turn import DialogPorts, run_turn, understand
from agent.model_client import Completion, ModelError


async def unavailable(*_args, **_kwargs):
    raise ModelError("unavailable", "Fixture: model unavailable")


class Dialog:
    def __init__(self, evidence=None):
        self.context = TurnContext()
        self.reads = []
        self.evidence = evidence or (lambda requests, now: EvidenceBundle())

    async def say(self, text, **fields):
        @asynccontextmanager
        async def open_reads():
            yield object()

        async def collect(understanding, context, *, stand, now):
            self.reads.append(understanding.requests)
            return self.evidence(understanding.requests, now)

        result = await run_turn(
            TurnInput(text=text, context=self.context, **fields),
            ports=DialogPorts(unavailable, collect, compose_answer),
            open_reads=open_reads, trusted_context=True,
        )
        self.context = result.context
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "topic", "field", "value"), [
    ("Привет, балик?", "balance", "aspect", None),
    ("балааанс", "balance", "aspect", None),
    ("какая абон плата", "tariff", "charge_scope", "allowance_fee"),
    ("как закинуть деньги", "payment", "payment_goal", "choose_amount"),
    ("списания по расписанию", "charges", "charge_scope", "scheduled"),
    ("подписки", "services", "service_view", "paid_subscriptions"),
    ("услуги", "services", "service_view", "managed"),
    ("отключи только мелодию вместо гудка", "services", "service_name", "Мелодия вместо гудка"),
    ("закончились гигабайты", "internet", "package_exhausted", True),
    ("остатки ГБ, минут и SMS", "internet", "package_exhausted", False),
    ("Подключи 3 ГБ", "services", "service_name", "3 гб"),
    ("Добавь интернет", "services", "service_name", "Пакет интернета"),
    ("Отключить услугу «Роуминг»", "services", "service_name", "роуминг"),
    ("Были ли вчера списания?", "charges", "day", "yesterday"),
    ("За что списали вчера?", "charges", "day", "yesterday"),
    ("Покажи предпоследнее платное списание", "charges", "charge_ordinal", "previous"),
])
async def test_stopcode_free_text_routes(text, topic, field, value):
    result = await understand(TurnInput(text=text, context=TurnContext()), model=unavailable,
                              deadline=time.monotonic() + 1)
    assert len(result.requests) == 1
    assert result.requests[0].topic == topic
    assert getattr(result.requests[0].slots, field) == value


@pytest.mark.asyncio
async def test_off_topic_to_whitelist_then_capabilities():
    dialog = Dialog(lambda requests, now: EvidenceBundle(missing=["regional_restriction_end"]))
    assert (await dialog.say("Столица Тайваня")).outcome == "off_topic"
    assert not dialog.reads
    await dialog.say("А хули инета нет")
    assert dialog.reads[-1][0].topic == "internet"
    when = await dialog.say("Когда заработает?")
    assert dialog.reads[-1][0].slots.whitelist_query == "timeline"
    assert "Подтверждённого срока" in when.events[0]["text"]
    resource = await dialog.say("RuTube работает?")
    assert dialog.reads[-1][0].slots.resource == "rutube"
    assert "не подтверждена" in resource.events[0]["text"]
    both = await dialog.say("Когда? RuTube?")
    assert {request.slots.whitelist_query for request in dialog.reads[-1]} == {"availability", "timeline"}
    assert all(text in both.events[0]["text"] for text in ("RuTube", "Подтверждённого срока"))
    count = len(dialog.reads)
    help_result = await dialog.say("Чем ты можешь помочь по Мотиву?")
    assert "балансом" in help_result.events[0]["text"]
    assert dialog.context.focus is None
    assert len(dialog.reads) == count


@pytest.mark.asyncio
async def test_mixed_symptoms_call_details_and_payment_goal():
    dialog = Dialog()
    await dialog.say("Нет инета и звонков")
    assert [request.topic for request in dialog.reads[-1]] == ["internet", "calls"]
    assert [focus.topic for focus in [dialog.context.focus, *dialog.context.related]] == ["internet", "calls"]
    assert "звонках" in (await dialog.say("А когда?")).events[0]["text"]
    await dialog.say("Про звонки")
    assert dialog.context.focus.topic == "calls"
    assert not dialog.context.related
    await dialog.say("Звонки не проходят")
    result = await dialog.say("Сегодня, из дома")
    assert dialog.reads[-1][0].slots.day == "today"
    assert dialog.reads[-1][0].slots.call_location == "home"
    assert result.outcome == "answered"
    await dialog.say("Пополнение", action_id="topup")
    payment = dialog.context.focus.id
    await dialog.say("Рассчитай сумму")
    assert dialog.reads[-1][0].refers_to == payment
    assert dialog.reads[-1][0].slots.payment_goal == "calculate_amount"


@pytest.mark.asyncio
async def test_call_followup_offers_human_instead_of_repeating_the_profile():
    rows = [{"label": "Исходящие звонки", "value": "Подключены по профилю"}]

    def evidence(requests, now):
        slots = requests[0].slots
        return EvidenceBundle(
            missing=["network_measurement_unavailable"],
            events=[{"type": "card", "title": "Проверка услуг связи", "rows": rows}],
            next_step=None if slots.day and slots.call_location else NextStep(
                kind="ask", guidance="Когда началась проблема со звонками и где она возникает?",
                pending_kind="call_details",
            ),
        )

    dialog = Dialog(evidence)
    await dialog.say("Привет, беда со связью")
    details = await dialog.say("До тещи дозвониться не могу")
    assert dialog.reads[-1][0].slots.symptom == "outgoing"
    assert any(event["type"] == "card" for event in details.events)
    offer = await dialog.say("Сегодня началась, на даче я")
    slots = dialog.reads[-1][0].slots
    assert (slots.day, slots.call_location, slots.symptom) == ("today", "outdoors", "outgoing")
    assert offer.outcome == "needs_input"
    assert offer.context.pending.kind == "operator_confirmation"
    assert [event["type"] for event in offer.events] == ["message", "operator_offer"]
    assert "Подключены по профилю" not in offer.events[0]["text"]
    assert any("оператор" in button["label"].lower() for button in offer.events[0]["buttons"])
    confirmed = await dialog.say("Да, передайте")
    assert [event["type"] for event in confirmed.events] == ["handoff"]


@pytest.mark.asyncio
async def test_second_unresolved_turn_offers_operator_and_decline_closes_it():
    dialog = Dialog()
    await dialog.say("У меня какая-то ерунда")
    result = await dialog.say("Опять то же самое")
    assert result.context.pending.kind == "operator_confirmation"
    assert [event["type"] for event in result.events] == ["message", "operator_offer"]
    declined = await dialog.say("Нет, спасибо")
    assert declined.context.pending is None
    assert not any(event["type"] == "handoff" for event in declined.events)
    assert (await dialog.say("Как списать?")).outcome == "needs_input"
    assert dialog.context.pending.kind == "payment_goal"
    await dialog.say("Оплатить абонплату")
    assert dialog.reads[-1][0].slots.payment_goal == "calculate_amount"


@pytest.mark.asyncio
async def test_payment_blocker_takes_precedence_over_device_advice():
    reason = "Не удалось подтвердить оставшийся лимит пополнения."
    dialog = Dialog(lambda requests, now: EvidenceBundle(
        missing=["payment_limit_unknown"],
        events=[{"type": "message", "text": reason}],
        next_step=NextStep(kind="offer_operator", guidance="Передать обращение оператору?"),
    ))
    result = await dialog.say("Нет сети")
    assert reason in result.events[0]["text"]
    assert "авиарежим" not in result.events[0]["text"].lower()
    assert dialog.context.pending.kind == "operator_confirmation"


@pytest.mark.asyncio
async def test_cooldown_reports_and_device_instructions_are_separate():
    def evidence(requests, now):
        slots = requests[0].slots
        if slots.device_topic:
            title = "Настройки APN" if slots.device_topic == "apn" else "Режим модема"
            excerpt = "Откройте настройки точки доступа." if slots.device_topic == "apn" else "Включите режим модема."
            return EvidenceBundle(articles=[ArticleExcerpt(article_id=slots.device_topic, title=title, excerpt=excerpt)])
        return EvidenceBundle(facts=[Fact(
            id="internet_diagnosis", kind="diagnosis", label="Причина", display_value="Охлаждение SIM",
            as_of=now, source="profile", subject_ref="internet",
        )])

    dialog = Dialog(evidence)
    await dialog.say("Интернет пропал")
    assert dialog.context.pending.kind == "sim_cooldown"
    await dialog.say("Можно купить пакет?")
    assert dialog.reads[-1][0].slots.cooldown_check == "package_purchase"
    await dialog.say("Сколько гигабайт у меня осталось?")
    assert dialog.context.pending.kind == "sim_cooldown"
    await dialog.say("Проверь, интернет всё ещё не работает")
    assert not any(check.source == "user_report" for check in dialog.context.checks)
    completed = await dialog.say("Я прошёл проверку по SMS, но интернет всё равно не работает. Проверь ещё раз")
    assert dialog.reads[-1][0].slots.cooldown_check == "sms_completed"
    assert any(check.source == "user_report" for check in dialog.context.checks)
    assert "всё ещё действует" in completed.events[0]["text"]
    await dialog.say("Ссылка из SMS не открывается")
    assert dialog.reads[-1][0].slots.cooldown_check == "sms_link_unavailable"
    assert dialog.context.pending.kind == "operator_confirmation"
    await dialog.say("Не")
    assert dialog.context.pending is None

    apn = await dialog.say("Настроить интернет", action_id="apn")
    assert apn.events[0]["text"].startswith("Откройте настройки точки доступа.")
    assert dialog.context.pending.kind == "apn_result"
    await dialog.say("Не помогло")
    assert dialog.context.pending.kind == "operator_confirmation"
    tethering = await dialog.say("Настроить интернет", action_id="tethering")
    assert "Включите режим модема." in tethering.events[0]["text"]
    assert dialog.context.pending is None


@pytest.mark.asyncio
async def test_refund_and_deactivation_require_current_confirmation():
    dialog = Dialog(lambda requests, now: EvidenceBundle(
        checks=[Check(label="Профиль", result="Проверен", source="profile")],
        next_step=NextStep(kind="ask", guidance="Какую подписку отключить?"),
    ))
    result = await dialog.say("Верните платёж и отключите подписку")
    assert [request.topic for request in dialog.reads[-1]] == ["payment", "services"]
    assert dialog.reads[-1][0].slots.payment_goal == "refund"
    assert dialog.context.pending.kind == "operator_confirmation"
    assert all(event["type"] != "handoff" for event in result.events)
    assert "Какую подписку отключить?" in result.events[0]["text"]
    declined = await dialog.say("Не")
    assert declined.outcome == "answered" and dialog.context.pending is None
    assert (await dialog.say("Передайте оператору")).outcome == "needs_input"
    assert (await dialog.say("Да")).outcome == "handoff"

    dialog = Dialog(lambda requests, now: EvidenceBundle(
        next_step=NextStep(kind="offer_service", guidance="Отключить выбранную услугу?"),
    ))
    await dialog.say("Отключить подписку")
    assert dialog.context.pending.kind == "service_choice"
    assert (await dialog.say("Передумал")).outcome == "answered"
    assert dialog.context.pending is None


@pytest.mark.asyncio
async def test_followup_uses_charge_reference_and_source_error_is_visible():
    def evidence(requests, now):
        if requests[0].refers_to == "charge.example":
            return EvidenceBundle(missing=["charge_detail_unavailable"])
        return EvidenceBundle(facts=[Fact(id="charge_amount", kind="charge_amount", label="Списано",
                                          display_value="10 ₽", as_of=now, source="profile",
                                          subject_ref="charge.example")])

    dialog = Dialog(evidence)
    await dialog.say("Последнее списание")
    result = await dialog.say("Что это?")
    assert dialog.reads[-1][0].refers_to == "charge.example"
    assert result.outcome == "needs_input"
    assert result.events[-1]["type"] == "operator_offer"


@pytest.mark.asyncio
async def test_model_can_add_known_symptom_without_erasing_local_intent():
    async def model(*_args, **_kwargs):
        return Completion(
            '{"scope":"motiv","act":"new_request","requests":[{"topic":"calls","intent":"no_connection",'
            '"refers_to":null,"needs_articles":false,"slots":{"aspect":"calls","symptom":"outgoing",'
            '"destination":null,"charge_ordinal":null,"day":null,"service_name":null,"step_result":null}}]}',
            "fixture", 0, None,
        )

    result = await understand(TurnInput(text="Балик и при наборе сразу ту-ту", context=TurnContext()),
                              model=model, deadline=time.monotonic() + 1)
    assert [request.topic for request in result.requests] == ["balance", "calls"]
    assert result.requests[1].slots.symptom == "outgoing"


@pytest.mark.asyncio
async def test_paid_subscription_scope_survives_short_followups():
    dialog = Dialog()
    await dialog.say("Какие подписки платные, а какие услуги входят в тариф?")
    assert [item.slots.service_view for item in dialog.reads[-1]] == ["paid_subscriptions", "tariff_included"]
    ref = dialog.context.focus.id
    await dialog.say("За какую из них было последнее списание?")
    (charge,) = dialog.reads[-1]
    assert charge.refers_to == ref and charge.slots.charge_scope == "paid_subscriptions"
    await dialog.say("Какие платные подписки у меня подключены?")
    await dialog.say("можно новые подклчить")
    assert dialog.reads[-1][0].slots.service_view == "available_subscriptions"
    await dialog.say("Вы про подписки или другие услуги?")
    assert dialog.reads[-1][0].slots.service_view == "available_subscriptions"


@pytest.mark.asyncio
async def test_new_subscription_without_context_asks_for_the_category():
    dialog = Dialog()
    question = await dialog.say("Можно новые подключить?")
    assert not dialog.reads and "платную подписку или другую услугу" in question.events[0]["text"]
    await dialog.say("Да, про платные подписки")
    assert dialog.reads[-1][0].slots.service_view == "available_subscriptions"


@pytest.mark.asyncio
async def test_roaming_remembers_destination_when_question_arrives_later():
    dialog = Dialog()
    trip = await dialog.say("Планирую путешествие")
    assert "В какой стране" in trip.events[0]["text"]
    await dialog.say("В Турцию")
    await dialog.say("А звонки сколько стоят?")
    (request,) = dialog.reads[-1]
    assert request.needs_articles and request.slots.destination == "Турция" and request.slots.aspect == "calls"
