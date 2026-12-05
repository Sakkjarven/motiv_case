"""Composer answers for status follow-ups, unavailable instructions and top-up fallbacks."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from agent.answer_composer import compose_answer
from agent.dialog_contracts import (
    AnswerInput,
    Fact,
    Focus,
    NextStep,
    Slots,
    TopicRequest,
    TurnContext,
    TurnInput,
    Understanding,
)
from agent.model_client import Completion, ModelError


AS_OF = datetime(2026, 12, 6, tzinfo=timezone.utc)
TARIFF_FALLBACK = "Ваш тариф — «Свой тариф Свердловская». Абонплата — 313,00 ₽."


def _fact(fact_id: str, kind: str, label: str, value: str, **fields) -> Fact:
    return Fact(id=fact_id, kind=kind, label=label, display_value=value,
                source="profile", as_of=AS_OF, **fields)


def _tariff_facts(*, with_status: bool) -> list[Fact]:
    facts = [
        _fact("tariff_name", "tariff_name", "Тариф", "Свой тариф Свердловская"),
        _fact("subscription_fee", "subscription_fee", "Абонплата", "313,00 ₽"),
    ]
    if with_status:
        facts.append(_fact("subscription_status", "status", "Статус списания абонплаты",
                           "Нет статуса неснятой абонплаты"))
    return facts


def _request(*, text: str, topic: str, facts: list[Fact], fallback: str,
             required=(), groups=(), next_step=None) -> AnswerInput:
    focus = Focus(id="focus_1", topic=topic, slots=Slots())
    return AnswerInput(
        turn=TurnInput(text=text, context=TurnContext(focus=focus)),
        understanding=Understanding(
            scope="motiv", act="followup",
            requests=[TopicRequest(topic=topic, intent=None, refers_to=focus.id,
                                   slots=Slots(), needs_articles=False)],
        ),
        facts=facts,
        next_step=next_step,
        required_fact_ids=list(required),
        required_fact_groups=[list(group) for group in groups],
        fallback_text=fallback,
    )


class FakeModel:
    def __init__(self, text: str):
        self.raw = json.dumps({"text": text, "article_ids": []}, ensure_ascii=False)
        self.calls = 0

    async def __call__(self, messages, *, timeout, temperature, max_tokens):
        self.calls += 1
        return Completion(text=self.raw, model="fake", elapsed_ms=0, usage=None)


class UnavailableModel:
    async def __call__(self, messages, **kwargs):
        raise ModelError("unavailable", "fixture")


async def _compose(request: AnswerInput, model) -> object:
    return await compose_answer(request, model=model, deadline=time.monotonic() + 10)


def _status_request(*, with_status: bool) -> AnswerInput:
    return _request(
        text="Спасибо. Щас тариф активировался?",
        topic="tariff",
        facts=_tariff_facts(with_status=with_status),
        fallback=TARIFF_FALLBACK,
        required=("tariff_name", "subscription_fee"),
    )


@pytest.mark.asyncio
async def test_activation_followup_does_not_fall_back_to_the_tariff_template():
    request = _status_request(with_status=True)
    result = await _compose(request, FakeModel(
        "Да, тариф активирован. Абонплата 313,00 ₽ уже списана.",
    ))

    assert result.source == "fallback"
    assert result.text != TARIFF_FALLBACK
    assert "активирован" in result.text.casefold()
    assert "статус тарифа" in result.text.casefold()
    assert "неснятой абонплаты нет" in result.text
    assert "Свой тариф Свердловская" in result.text
    assert "313,00 ₽" in result.text


@pytest.mark.asyncio
async def test_activation_followup_without_a_confirmed_status_says_so():
    result = await _compose(_status_request(with_status=False), FakeModel(
        "Да, тариф активирован. Абонплата уже списана.",
    ))

    assert result.source == "fallback"
    assert result.text != TARIFF_FALLBACK
    assert "статус активации тарифа не подтверждён" in result.text
    assert "Свой тариф Свердловская" in result.text
    assert "313,00 ₽" in result.text


@pytest.mark.asyncio
async def test_honest_model_status_answer_keeps_its_wording_and_adds_the_facts():
    result = await _compose(_status_request(with_status=True), FakeModel(
        "Не могу подтвердить, что тариф активировался. Проверьте статус в приложении МОТИВ.",
    ))

    assert result.source == "model"
    assert result.text.startswith("Не могу подтвердить, что тариф активировался.")
    assert "Ваш тариф — «Свой тариф Свердловская»." in result.text
    assert "Абонплата — 313,00 ₽." in result.text


@pytest.mark.asyncio
async def test_unpaid_subscription_status_does_not_claim_the_tariff_is_active():
    request = _request(
        text="Спасибо. Щас тариф активировался?",
        topic="tariff",
        facts=[
            _fact("tariff_name", "tariff_name", "Тариф", "Свой тариф Свердловская"),
            _fact("subscription_fee", "subscription_fee", "Абонплата", "313,00 ₽"),
            _fact("subscription_status", "status", "Статус списания абонплаты", "Абонплата не списана"),
        ],
        fallback=TARIFF_FALLBACK,
        required=("tariff_name", "subscription_fee"),
    )

    result = await _compose(request, UnavailableModel())

    assert "абонплата пока не списана" in result.text.casefold()
    assert "активацию тарифа" in result.text and "нельзя" in result.text
    assert "313,00 ₽" in result.text


@pytest.mark.asyncio
async def test_model_status_answer_backed_by_a_status_marker_is_preserved():
    result = await _compose(_status_request(with_status=True), FakeModel(
        "Тариф «{{tariff_name}}» активен: {{subscription_status}}. Абонплата — {{subscription_fee}}.",
    ))

    assert result.source == "model"
    assert "активен" in result.text
    assert "Нет статуса неснятой абонплаты" in result.text
    assert "313,00 ₽" in result.text


@pytest.mark.asyncio
async def test_generic_model_draft_does_not_replace_a_status_answer():
    result = await _compose(_status_request(with_status=False), FakeModel(
        "Я сверил данные по вашему запросу.",
    ))

    assert result.source == "fallback"
    assert "статус активации тарифа не подтверждён" in result.text
    assert "Я сверил данные" not in result.text


@pytest.mark.asyncio
async def test_payment_status_question_uses_the_last_confirmed_payment():
    request = _request(
        text="Оплата прошла?",
        topic="payment",
        facts=[
            _fact("last_payment_amount", "status", "Последнее пополнение", "500,00 ₽"),
            _fact("last_payment_date", "date", "Дата пополнения", "05.12.2026"),
        ],
        fallback="Подтверждённое пополнение в доступной истории не найдено.",
    )

    result = await _compose(request, UnavailableModel())

    assert "Последнее пополнение — 500,00 ₽ от 05.12.2026." in result.text
    assert "Если вы пополняли позже" in result.text


@pytest.mark.asyncio
async def test_unavailable_instruction_is_not_repeated_twice():
    fallback = ("Проверенной инструкции по этой настройке сейчас нет. "
                "Подтверждённая инструкция по этой настройке сейчас недоступна.")
    request = _request(
        text="Раздать интернет",
        topic="device",
        facts=[],
        fallback=fallback,
        next_step=NextStep(kind="advise",
                           guidance="Подтверждённая инструкция по этой настройке сейчас недоступна."),
    )

    result = await _compose(request, UnavailableModel())

    assert result.text.casefold().count("инструкц") == 1


@pytest.mark.asyncio
async def test_topup_fallback_shows_the_available_limit_instead_of_a_card_pointer():
    fallback = "Результаты проверки в карточке. Выберите сумму и подтвердите оплату самостоятельно."
    request = _request(
        text="как закинуть деньги на баланс",
        topic="payment",
        facts=[_fact("payment_limit", "status", "Остаток лимита пополнения", "1000,00 ₽")],
        fallback=fallback,
        next_step=NextStep(kind="offer_topup",
                           guidance="Выберите сумму и подтвердите оплату самостоятельно."),
    )

    result = await _compose(request, UnavailableModel())

    assert result.text == ("Остаток лимита пополнения — 1000,00 ₽. "
                           "Выберите сумму и подтвердите оплату самостоятельно.")
    assert "Результаты проверки в карточке" not in result.text


@pytest.mark.asyncio
async def test_topup_fallback_shows_the_calculated_amount():
    request = _request(
        text="Сколько нужно пополнить?",
        topic="payment",
        facts=[_fact("minimum_topup", "minimum_topup", "Необходимо по расчёту", "193,01 ₽")],
        fallback="Результаты проверки в карточке.",
    )

    result = await _compose(request, UnavailableModel())

    assert result.text == "Необходимо по расчёту — 193,01 ₽."


@pytest.mark.asyncio
async def test_the_same_balance_question_can_repeat_the_same_safe_answer():
    request = _request(
        text="Какой у меня баланс?",
        topic="balance",
        facts=[_fact("balance", "balance", "Баланс", "120,00 ₽")],
        fallback="Баланс — 120,00 ₽.",
        required=("balance",),
    )
    model = FakeModel("На счёте {{balance}}.")

    first = await _compose(request, model)
    second = await _compose(request, model)

    assert first.source == second.source == "model"
    assert first.text == second.text == "На счёте 120,00 ₽."
