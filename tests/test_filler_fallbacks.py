"""Regressions for short fillers and the white-list/payment fallback artifacts."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

from agent.dialog_contracts import (
    ContextMessage, EvidenceBundle, Fact, Focus, NextStep, Pending, Slots, TurnContext, TurnInput,
)
from agent.dialog_turn import (
    FILLER_REPLY, FILLER_REPLY_NO_CONTEXT, DialogPorts, _clean_model_slots, _validate_model, run_turn,
)
from agent.intent_classifier import Intent
from agent.model_client import ModelError


def slots(**updates):
    return Slots.model_validate(dict.fromkeys(Slots.model_fields) | updates)


async def unavailable(*_args, **_kwargs):
    raise ModelError("unavailable", "Fixture: model unavailable")


class SpyModel:
    """Fails the test if understanding calls the model for a locally handled turn."""

    def __init__(self):
        self.calls = 0

    async def __call__(self, messages, **_kwargs):
        self.calls += 1
        raise AssertionError(f"model called for {messages[-1]['content'][:120]}")


class Dialog:
    def __init__(self, *, model=None, collector=None, composer=unavailable, context=None):
        self.context = context or TurnContext()
        self.model = model or unavailable
        self.collector = collector or (lambda requests, now: EvidenceBundle())
        self.composer = composer
        self.reads = []
        self.results = []

    async def say(self, text, **fields):
        @asynccontextmanager
        async def open_reads():
            yield object()

        async def collect(understanding, context, *, stand, now):
            self.reads.append(understanding.requests)
            return self.collector(understanding.requests, now)

        result = await run_turn(
            TurnInput(text=text, context=self.context, **fields),
            ports=DialogPorts(self.model, collect, self.composer),
            open_reads=open_reads, trusted_context=True,
        )
        self.context = result.context
        self.results.append(result)
        return result


def message_text(result):
    return next(event for event in result.events if event["type"] == "message")["text"]


def cards(result):
    return [event for event in result.events if event["type"] == "card"]


def buttons(result):
    return [button for event in result.events for button in event.get("buttons", ())]


def dialog_context(*, focus=None, **updates):
    return TurnContext(
        focus=focus or Focus(id="internet_1", topic="internet", slots=slots()),
        history=[
            ContextMessage(role="user", content="А хули инета нет"),
            ContextMessage(role="assistant", content="Часть ресурсов доступна через белый список МОТИВ."),
        ],
        **updates,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["и все", "и всё", "ну", "да", "ок", "понял"])
async def test_short_fillers_stay_local_and_do_not_repeat_the_previous_answer(text):
    model = SpyModel()
    dialog = Dialog(model=model, context=dialog_context(
        pending=Pending(id="topic_1", kind="topic", question="Уточните вопрос"),
    ))

    result = await dialog.say(text)

    assert model.calls == 0
    assert message_text(result) == FILLER_REPLY
    assert dialog.reads == []
    assert result.outcome == "answered"


@pytest.mark.asyncio
async def test_filler_without_context_is_not_a_greeting_stub():
    model = SpyModel()
    dialog = Dialog(model=model)

    result = await dialog.say("и все")

    assert model.calls == 0
    assert message_text(result) == FILLER_REPLY_NO_CONTEXT
    assert "Я ассистент поддержки МОТИВ" not in message_text(result)


@pytest.mark.asyncio
async def test_filler_after_white_list_does_not_trigger_understanding_error():
    model = SpyModel()
    dialog = Dialog(model=model, context=dialog_context(
        focus=Focus(id="internet_1", topic="internet",
                    slots=slots(device_topic="white_list", service_name="белый список")),
    ))

    result = await dialog.say("и все")

    assert model.calls == 0
    assert "Не удалось разобрать" not in message_text(result)
    assert message_text(result) == FILLER_REPLY
    assert dialog.reads == []


@pytest.mark.asyncio
async def test_consent_after_operator_offer_still_hands_off():
    dialog = Dialog(context=TurnContext(pending=Pending(
        id="operator_1", kind="operator_confirmation", question="Передать обращение оператору?",
    )))

    result = await dialog.say("да")

    assert result.outcome == "handoff"
    assert any(event["type"] == "handoff" for event in result.events)
    assert not any(event["type"] == "message" and FILLER_REPLY in event.get("text", "")
                   for event in result.events)


@pytest.mark.asyncio
async def test_decline_after_service_choice_is_handled_before_the_filler():
    dialog = Dialog(context=TurnContext(pending=Pending(
        id="service_1", kind="service_choice", question="Отключить выбранную услугу?",
    )))

    result = await dialog.say("нет")

    assert dialog.context.pending is None
    assert result.outcome == "answered"
    assert message_text(result) == "Хорошо, закрыл предложение об изменении услуги."


@pytest.mark.asyncio
async def test_white_list_timeline_question_skips_the_model_when_context_remembers_it():
    for context in (
        dialog_context(focus=Focus(id="internet_1", topic="internet",
                                   slots=slots(device_topic="white_list"))),
        dialog_context(focus=Focus(id="internet_1", topic="internet",
                                   slots=slots(service_name="белый список"))),
        dialog_context(),
    ):
        model = SpyModel()
        dialog = Dialog(model=model, context=context)

        result = await dialog.say("когда заработает?")

        assert model.calls == 0
        assert dialog.reads
        assert dialog.reads[-1][0].slots.whitelist_query == "timeline"
        assert "Не удалось разобрать" not in message_text(result)
        assert "срока" in message_text(result).casefold()


def test_captured_model_reply_with_conflicting_intent_is_accepted():
    turn = TurnInput(text="когда заработает?", context=dialog_context())
    raw = (
        '{"scope":"motiv","act":"followup","requests":[{"topic":"internet",'
        '"intent":"no_connection","refers_to":"internet_1","slots":{"symptom":"no_network"},'
        '"needs_articles":false}]}'
    )

    result = _validate_model(raw, turn)

    assert len(result.requests) == 1
    assert result.requests[0].topic == "internet"
    assert result.requests[0].intent is None


def test_model_white_list_device_topic_alias_is_normalized():
    assert _clean_model_slots({"device_topic": "whitelist"})["device_topic"] == "white_list"


def test_allowed_calls_no_connection_route_keeps_its_intent():
    context = TurnContext(focus=Focus(id="calls_1", topic="calls", slots=slots()))
    turn = TurnInput(text="не могу дозвониться", context=context)
    raw = (
        '{"scope":"motiv","act":"followup","requests":[{"topic":"calls",'
        '"intent":"no_connection","refers_to":"calls_1","slots":{"aspect":"calls"},'
        '"needs_articles":false}]}'
    )

    result = _validate_model(raw, turn)

    assert result.requests[0].intent == Intent.NO_CONNECTION


@pytest.mark.asyncio
async def test_payment_fallback_shows_the_limit_and_keeps_the_topup_card():
    now = datetime.now(timezone.utc)

    def payment_evidence(requests, _now):
        assert requests[0].topic == "payment"
        assert requests[0].slots.payment_goal == "choose_amount"
        return EvidenceBundle(
            facts=[Fact(
                id="payment_limit", kind="status", label="Остаток лимита пополнения",
                display_value="1000,00 ₽", source="profile", as_of=now, subject_ref="payment",
            )],
            events=[{
                "type": "card", "title": "Пополнение баланса",
                "rows": [{"label": "Остаток лимита пополнения", "value": "1000,00 ₽"}],
                "buttons": [{"kind": "topup", "label": "Выбрать сумму"}],
            }],
            next_step=NextStep(kind="offer_topup",
                               guidance="Выберите сумму и подтвердите оплату самостоятельно."),
        )

    dialog = Dialog(collector=payment_evidence)

    result = await dialog.say("как закинуть деньги")

    text = message_text(result)
    assert "1000,00 ₽" in text
    assert "Выберите сумму" in text
    assert "Результаты проверки в карточке" not in text
    assert any(event["title"] == "Пополнение баланса" for event in cards(result))
    assert any(button.get("kind") == "topup" for button in buttons(result))


@pytest.mark.asyncio
async def test_missing_apn_instruction_is_not_repeated_twice():
    dialog = Dialog(collector=lambda requests, now: EvidenceBundle())

    result = await dialog.say("Настроить APN", action_id="apn")

    text = message_text(result)
    assert text.casefold().count("инструкц") == 1
    assert "Проверенной инструкции" not in text
    assert text == "Подтверждённая инструкция по настройке APN сейчас недоступна."
