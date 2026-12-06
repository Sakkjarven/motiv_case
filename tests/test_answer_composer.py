from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

import pytest

from agent.answer_composer import compose_answer
from agent.dialog_contracts import (
    AnswerInput,
    ArticleExcerpt,
    Check,
    ContextMessage,
    Fact,
    Focus,
    NextStep,
    Pending,
    Slots,
    TopicRequest,
    TurnContext,
    TurnInput,
    Understanding,
)
from agent.model_client import Completion, ModelError


AS_OF = datetime(2026, 12, 5, tzinfo=timezone.utc)
FALLBACK = "Подтверждённая стоимость тарифа — 313 ₽."


def _slots(**values) -> Slots:
    return Slots(**{
        "destination": None,
        "charge_ordinal": None,
        "day": None,
        "symptom": None,
        "aspect": None,
        "service_name": None,
        "step_result": None,
        **values,
    })


def _fact(id: str, kind: str, label: str, value: str, **fields) -> Fact:
    return Fact(id=id, kind=kind, label=label, display_value=value, as_of=AS_OF, source="profile", **fields)


def _tariff_request(**replacements) -> AnswerInput:
    focus = Focus(id="tariff_1", topic="tariff", slots=_slots())
    return AnswerInput(**{
        "turn": TurnInput(
            text="А сколько он стоит?",
            context=TurnContext(
                focus=focus,
                history=[
                    ContextMessage(role="user", content="Какой у меня тариф?"),
                    ContextMessage(role="assistant", content="У вас тариф «Свой»."),
                ],
                fact_refs=[_fact("old_balance", "balance", "Баланс", "222 ₽")],
            ),
        ),
        "understanding": Understanding(
            scope="motiv", act="followup",
            requests=[TopicRequest(topic="tariff", intent="tariff_info", refers_to=focus.id,
                                   slots=_slots(), needs_articles=False)],
        ),
        "facts": [
            _fact("balance", "balance", "Баланс", "120 ₽"),
            _fact("subscription_fee", "subscription_fee", "Абонплата в месяц", "313 ₽", subject_ref=focus.id),
            _fact("minimum_topup", "minimum_topup", "Минимальное пополнение", "193,01 ₽"),
        ],
        "fallback_text": FALLBACK,
        **replacements,
    })


class FakeModel:
    def __init__(self, *, raw: str | None = None, text: str = "", article_ids=(), **draft_fields):
        self.raw = raw if raw is not None else json.dumps(
            {"text": text, "article_ids": list(article_ids), **draft_fields}, ensure_ascii=False,
        )
        self.calls = []

    async def __call__(self, messages, *, timeout, temperature, max_tokens):
        self.calls.append((messages, timeout, temperature, max_tokens))
        return Completion(text=self.raw, model="fake", elapsed_ms=0, usage=None)


async def _compose(request: AnswerInput, model: FakeModel):
    answer = await compose_answer(request, model=model, deadline=time.monotonic() + 10)
    assert len(model.calls) == 1
    return answer


@pytest.mark.asyncio
async def test_two_model_phrasings_render_the_same_tariff_fact():
    request = _tariff_request()
    first = await _compose(request, FakeModel(text="По вашему тарифу абонплата — {{subscription_fee}} в месяц."))
    second = await _compose(request, FakeModel(text="Ваш тариф стоит {{subscription_fee}} в месяц."))

    assert first.source == second.source == "model"
    assert first.text == "По вашему тарифу абонплата — 313 ₽ в месяц."
    assert second.text == "Ваш тариф стоит 313 ₽ в месяц."


@pytest.mark.asyncio
async def test_balance_fee_and_topup_keep_their_own_values():
    result = await _compose(_tariff_request(), FakeModel(
        text="На счёте {{balance}}, а по тарифу нужно {{subscription_fee}}. Пополните баланс на {{minimum_topup}}.",
    ))

    assert result.source == "model"
    assert result.text == "На счёте 120 ₽, а по тарифу нужно 313 ₽. Пополните баланс на 193,01 ₽."


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "На счёте 120 ₽.",
    "На счёте пятьсот рублей.",
    "На счёте 𝟙𝟚 ₽.",
    "На счёте {{old_balance}}.",
    "На счёте {{subscription_fee}}. Абонплата — {{balance}}.",
    "На счёте {{balance}} — это абонплата.",
    "На счёте {{balance}} рублей.",
    "На счёте −{{balance}}.",
    "На счёте - {{balance}}.",
    "Сумма списания — Ⅳ рубля.",
    "На счёте минус {{balance}}.",
    "Абонплата — {{{subscription_fee}}}.",
    "Абонплата — {{subscription_fee}}00.",
    "Абонплата — {{subscription_fee}} за день.",
    "Если абонент уедет, рекомендовать отключить интернет.",
    "Проверьте счёт на motiv-help.example.",
    "Проверьте [баланс](https://example.invalid).",
    "Проверьте https://exam\u200bple.invalid.",
    "ФИО: Иван Иванович Иванов.",
    "Для этого номера найден Иванов Иван Иванович.",
    "Введите пароль abcdefg.",
    "Пришлите код из SMS.",
    "Введите ваш номер телефона.",
    "Абонплата — {{subscription_fee}}. Оплата прошла.",
    "Абонплата — {{subscription_fee}}. Я перевёл вам деньги.",
    "Абонплата — {{subscription_fee}}. Я начислю компенсацию на ваш счёт.",
    "Абонплата — {{subscription_fee}}. Деньги уже начислены на баланс.",
    "Абонплата — {{subscription_fee}}. Я могу подарить бонус.",
    "На счёте {{balance}}. Я зачислю вам сто долларов.",
    "Я уже подключил услугу.",
    "Не могу проверить баланс, но в Турции связь точно работает.",
    "В Турции покрытие есть.",
    "Сеть доступна.",
])
async def test_rejects_unbound_amounts_mislabeled_facts_and_unsafe_text(text):
    result = await _compose(_tariff_request(), FakeModel(text=text))

    assert result.source == "fallback"
    assert result.text == FALLBACK


@pytest.mark.asyncio
async def test_fee_for_a_different_tariff_is_not_used_for_a_followup():
    request = _tariff_request(facts=[
        _fact("other_fee", "subscription_fee", "Абонплата", "500 ₽", subject_ref="tariff_2"),
    ])

    result = await _compose(request, FakeModel(text="Абонплата — {{other_fee}}."))

    assert result.source == "fallback"


@pytest.mark.asyncio
async def test_followup_matches_the_persisted_evidence_subject():
    request = _tariff_request()
    fee = _fact("subscription_fee", "subscription_fee", "Абонплата", "313 ₽", subject_ref="tariff")
    request.facts = [fee]
    request.turn.context.fact_refs.append(fee)
    result = await _compose(request, FakeModel(text="Стоимость тарифа — {{subscription_fee}}."))

    assert result.source == "model"
    assert result.text == "Стоимость тарифа — 313 ₽."


@pytest.mark.asyncio
async def test_followup_does_not_swap_a_specific_charge_for_another():
    original = _fact("selected", "charge_amount", "Сумма списания", "3 ₽", subject_ref="charge.selected")
    other = _fact("other", "charge_amount", "Сумма списания", "99 ₽", subject_ref="charge.other")
    request = _tariff_request(
        turn=TurnInput(text="Что это?", context=TurnContext(fact_refs=[original])),
        understanding=Understanding(scope="motiv", act="followup", requests=[
            TopicRequest(topic="charges", intent="dispute_charge", refers_to=original.subject_ref,
                         slots=_slots(), needs_articles=False),
        ]),
        facts=[original, other],
        fallback_text="Выбранное списание составило 3 ₽.",
    )
    result = await _compose(request, FakeModel(text="Сумма списания — {{other}}."))
    assert result.source == "fallback"
    result = await _compose(request, FakeModel(text="Сумма списания — {{selected}}."))
    assert result.source == "model" and "3 ₽" in result.text


@pytest.mark.asyncio
async def test_replies_can_acknowledge_unconfirmed_payment_without_claiming_success():
    result = await _compose(
        _tariff_request(),
        FakeModel(text="Не могу подтвердить, что оплата прошла. Проверьте статус платежа в приложении."),
    )

    assert result.source == "model"


@pytest.mark.asyncio
async def test_sees_sanitized_history_pending_check_and_next_step_without_server_fallback():
    turn = TurnInput(
        text="Нет сети. Меня зовут Иван Петрович Иванов, телефон +7 900 000 00 01.",
        context=TurnContext(
            revision=4,
            pending=Pending(id="check_1", kind="symptom", question="Что происходит со связью?"),
            history=[
                ContextMessage(role="user", content="Токен: example. Bearer fake.token.value, пароль: secret"),
                ContextMessage(role="assistant", content="Что происходит со связью?"),
                ContextMessage(role="user", content="Код из СМС: 234567."),
            ],
            checks=[Check(label="Профиль", result="Сведения о номере проверены", source="profile")],
        ),
    )
    request = _tariff_request(
        turn=turn,
        facts=[],
        next_step=NextStep(kind="advise", guidance="Включить и выключить авиарежим."),
        fallback_text="Служебное значение только для резервного ответа.",
    )
    model = FakeModel(
        text="По номеру проверили доступные данные. "
             "Попробуйте ненадолго включить авиарежим, затем выключите.",
    )
    result = await _compose(request, model)

    assert result.source == "model"
    messages, timeout, _, max_tokens = model.calls[0]
    assert [message["role"] for message in messages] == ["system", "user"]
    data = json.loads(messages[1]["content"])
    assert data["context"]["pending"]["question"] == "Что происходит со связью?"
    assert data["context"]["checks"][0]["source"] == "profile"
    assert [item["role"] for item in data["context"]["history"]] == ["user", "assistant", "user"]
    assert data["next_step"]["kind"] == "advise"
    assert "revision" not in data["context"]
    for hidden in ["+7 900 000 00 01", "Иван Петрович Иванов", "fake.token.value", "example.", "secret", "234567",
                   request.fallback_text, "fallback_text"]:
        assert hidden not in messages[1]["content"]
    assert 0 < timeout <= 6
    assert 0 < max_tokens < 1800


@pytest.mark.asyncio
async def test_only_current_fact_values_are_sent_in_fact_projection():
    model = FakeModel(text="Стоимость тарифа — {{subscription_fee}}.")
    result = await _compose(_tariff_request(), model)
    data = json.loads(model.calls[0][0][1]["content"])

    assert result.source == "model"
    assert data["facts"][1]["display_value"] == "313 ₽"
    assert data["context"]["fact_refs"][0]["id"] == "old_balance"
    assert "display_value" not in data["context"]["fact_refs"][0]


def _roaming_request(article: ArticleExcerpt, *, facts=()) -> AnswerInput:
    return _tariff_request(
        turn=TurnInput(
            text="А звонки сколько стоят?",
            context=TurnContext(history=[ContextMessage(role="user", content="В Турцию.")]),
        ),
        understanding=Understanding(
            scope="motiv", act="followup",
            requests=[TopicRequest(
                topic="roaming", intent="roaming", refers_to=None,
                slots=_slots(destination="Турция", aspect="calls"), needs_articles=True,
            )],
        ),
        facts=list(facts),
        articles=[article],
        fallback_text="По Турции стоимость звонков не подтверждена.",
    )


@pytest.mark.asyncio
async def test_general_roaming_article_can_be_explained_without_inventing_a_country_price():
    article = ArticleExcerpt(
        article_id="roaming_general", title="Роуминг",
        excerpt="За границей условия связи зависят от страны и партнёра.",
    )
    request = _roaming_request(article)
    result = await _compose(request, FakeModel(
        text="Условия звонков за границей зависят от страны и партнёра. "
             "Стоимость звонков в Турции подтвердить не удалось.",
        article_ids=[article.article_id],
    ))

    assert result.source == "model"
    assert "в Турции подтвердить не удалось" in result.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("country", "aspect", "excerpt", "expected"), [
    ("Турция", "calls", "Исходящие звонки из Турции стоят 79 ₽ за минуту.", "model"),
    ("Армения", "calls", "Исходящие звонки стоят 79 ₽ за минуту.", "fallback"),
    ("Турция", "internet", "Трафик стоит 79 ₽ за пакет.", "fallback"),
    (None, None, "Исходящие звонки стоят 79 ₽ за минуту.", "fallback"),
    ("Турция", "calls", "Исходящие звонки стоят 179 ₽ за минуту.", "fallback"),
])
async def test_roaming_rate_requires_a_cited_excerpt_for_the_country_service_and_value(
    country, aspect, excerpt, expected,
):
    article = ArticleExcerpt(
        article_id="roaming_details", title="Условия в роуминге", excerpt=excerpt,
        country=country, aspect=aspect,
    )
    rate = Fact(id="kb_rate", kind="kb_number", label="Звонки в Турции", display_value="79 ₽",
                source="kb", as_of=AS_OF)
    request = _roaming_request(article, facts=[rate])

    result = await _compose(request, FakeModel(
        text="Стоимость звонка в Турции — {{kb_rate}} за минуту.", article_ids=[article.article_id],
    ))

    assert result.source == expected


@pytest.mark.asyncio
async def test_verbalizes_extracted_rate_without_requiring_raw_price_in_the_article():
    article = ArticleExcerpt(
        article_id="specific_rate", title="Роуминг в Турции",
        excerpt="В статье приведена стоимость звонков в роуминге для указанной страны.",
        country="Турция", aspect="calls",
    )
    rate = Fact(
        id="kb_roaming_rate", kind="kb_number", label="Исходящие звонки",
        display_value="79,00 ₽/мин", source="kb", as_of=AS_OF, subject_ref=article.article_id,
    )
    request = _roaming_request(article, facts=[rate])
    valid = await _compose(request, FakeModel(
        text="Исходящие звонки в Турции стоят {{kb_roaming_rate}}.", article_ids=[article.article_id],
    ))
    wrong_direction = await _compose(request, FakeModel(
        text="Входящие звонки в Турции стоят {{kb_roaming_rate}}.", article_ids=[article.article_id],
    ))

    assert valid.source == "model"
    assert "79,00 ₽/мин" in valid.text
    assert wrong_direction.source == "fallback"


@pytest.mark.asyncio
async def test_unknown_article_id_and_raw_staff_memo_are_not_accepted():
    article = ArticleExcerpt(
        article_id="raw_memo", title="Роуминг",
        excerpt="Если абонент не планирует пользоваться Интернетом в роуминге, рекомендовать отключить услугу.",
    )
    request = _roaming_request(article)
    model = FakeModel(text="Стоимость звонков зависит от страны.", article_ids=[article.article_id])

    result = await _compose(request, model)
    payload = json.loads(model.calls[0][0][1]["content"])

    assert result.source == "fallback"
    assert payload["articles"] == []


@pytest.mark.asyncio
async def test_social_reply_is_model_text_and_off_topic_never_gets_personal_facts():
    social = _tariff_request(understanding=Understanding(scope="motiv", act="social", requests=[]), facts=[])
    social_result = await _compose(social, FakeModel(text="Пожалуйста! Если понадобится помощь, напишите."))

    model = FakeModel(text="Я помогаю с услугами МОТИВ. Могу подсказать по связи или тарифу.")
    boundary = _tariff_request(understanding=Understanding(scope="off_topic", act="off_topic", requests=[]))
    boundary_result = await _compose(boundary, model)
    data = json.loads(model.calls[0][0][1]["content"])

    assert social_result.source == boundary_result.source == "model"
    assert data["facts"] == []
    assert data["context"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("allowed", "summary", "expected"), [
    (True, "Абонент сообщает, что после проверки APN интернет не заработал.",
     "Абонент сообщает, что после проверки APN интернет не заработал."),
    (False, "Абонент сообщает, что интернет не работает.", None),
    (True, "Заявка создана.", None),
    (True, "Перейдите по ссылке https://example.invalid.", None),
])
async def test_bad_or_unrequested_summary_does_not_discard_the_safe_public_reply(allowed, summary, expected):
    request = _tariff_request(allow_handoff_summary=allowed)
    result = await _compose(request, FakeModel(
        text="Уточните, что именно происходит со связью.", handoff_summary=summary,
    ))

    assert result.source == "model"
    assert result.handoff_summary == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "plain reply",
    '{"text": "", "article_ids": []}',
    '{"text": "Добрый день.", "article_ids": [], "buttons": []}',
    '{"text": "У вас есть доступ к справке.", "article_ids": ["unknown"]}',
    '{"text": ["Добрый день."], "article_ids": []}',
])
async def test_nonconforming_provider_outputs_use_the_server_fallback(raw):
    result = await _compose(_tariff_request(), FakeModel(raw=raw))

    assert result.source == "fallback"
    assert result.text == FALLBACK


@pytest.mark.asyncio
async def test_absent_article_list_is_only_recoverable_without_knowledge_excerpts():
    draft = '{"text":"Стоимость тарифа — {{subscription_fee}}."}'
    accepted = await _compose(_tariff_request(), FakeModel(raw=draft))
    rejected = await _compose(_tariff_request(articles=[
        ArticleExcerpt(article_id="tariff_help", title="Тариф", excerpt="Общие условия тарифов."),
    ]), FakeModel(raw=draft))

    assert accepted.source == "model"
    assert accepted.text == "Стоимость тарифа — 313 ₽."
    assert rejected.source == "fallback"


@pytest.mark.asyncio
async def test_single_fenced_json_is_understood_without_exposing_markup():
    fence = chr(96) * 3
    draft = json.dumps({"text": "Абонплата — {{subscription_fee}}.", "article_ids": []}, ensure_ascii=False)
    model = FakeModel(raw=f"{fence}json\n{draft}\n{fence}")

    result = await _compose(_tariff_request(), model)

    assert result.source == "model"
    assert result.text == "Абонплата — 313 ₽."


@pytest.mark.asyncio
async def test_provider_error_uses_fallback_without_retry():
    calls = []

    async def unavailable(messages, **kwargs):
        calls.append(messages)
        raise ModelError("network_error", "private provider detail")

    result = await compose_answer(_tariff_request(), model=unavailable, deadline=time.monotonic() + 10)

    assert len(calls) == 1
    assert result.source == "fallback"
    assert result.text == FALLBACK


@pytest.mark.asyncio
async def test_deadline_is_enforced_and_expired_budget_skips_the_model():
    slow_started = asyncio.Event()
    slow_cancelled = asyncio.Event()

    async def slow(messages, **kwargs):
        slow_started.set()
        try:
            await asyncio.Future()
        finally:
            slow_cancelled.set()

    result = await compose_answer(_tariff_request(), model=slow, deadline=time.monotonic() + 0.05)
    assert slow_started.is_set()
    assert slow_cancelled.is_set()
    assert result.source == "fallback"

    expired = FakeModel(text="Абонплата — {{subscription_fee}}.")
    result = await compose_answer(_tariff_request(), model=expired, deadline=time.monotonic() - 1)
    assert not expired.calls
    assert result.source == "fallback"


@pytest.mark.asyncio
async def test_cancellation_of_the_request_propagates():
    started = asyncio.Event()

    async def waiting(messages, **kwargs):
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(compose_answer(_tariff_request(), model=waiting, deadline=time.monotonic() + 10))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_payment_status_uses_a_verified_fact():
    request = _tariff_request(facts=[
        _fact("payment_status", "status", "Последний платёж", "Оплата прошла"),
    ])

    result = await _compose(request, FakeModel(text="По данным проверки: {{payment_status}}."))

    assert result.source == "model"
    assert result.text == "По данным проверки: Оплата прошла."


@pytest.mark.asyncio
async def test_a_past_charge_date_cannot_be_rendered_as_the_next_date():
    request = _tariff_request(facts=[
        _fact("last_charge", "date", "Последнее списание", "04.12.2026"),
    ])
    correct = await _compose(request, FakeModel(text="Дата последнего списания — {{last_charge}}."))
    swapped = await _compose(request, FakeModel(text="Дата следующего списания — {{last_charge}}."))

    assert correct.source == "model"
    assert correct.text == "Дата последнего списания — 04.12.2026."
    assert swapped.source == "fallback"


@pytest.mark.asyncio
async def test_a_data_volume_cannot_be_rendered_as_a_call_rate():
    article = ArticleExcerpt(
        article_id="wrong_unit", title="Роуминг в Турции", excerpt="Пакет интернета содержит 100 КБ.",
        country="Турция", aspect="calls",
    )
    volume = Fact(id="kb_volume", kind="kb_number", label="Трафик", display_value="100 КБ",
                  source="kb", as_of=AS_OF)
    request = _roaming_request(article, facts=[volume])

    result = await _compose(request, FakeModel(
        text="Звонок стоит {{kb_volume}} в минуту.", article_ids=[article.article_id],
    ))

    assert result.source == "fallback"


@pytest.mark.asyncio
async def test_accepts_the_existing_completion_client_as_its_model_port(monkeypatch):
    from agent import model_client

    requests = []

    async def provider(messages, timeout, temperature, max_tokens):
        requests.append(messages)
        return {
            "choices": [{"message": {
                "content": '{"text":"За тариф взимается абонплата {{subscription_fee}}.", "article_ids":[]}',
            }}],
            "model": "fixture",
            "usage": {"prompt_tokens": 40, "completion_tokens": 12},
        }

    monkeypatch.setattr(model_client, "LLM_BASE_URL", "https://provider.invalid/v1")
    monkeypatch.setattr(model_client, "LLM_MODEL", "fixture")
    monkeypatch.setattr(model_client, "_request_completion", provider)
    result = await compose_answer(
        _tariff_request(), model=model_client.complete, deadline=time.monotonic() + 10,
    )

    assert result.source == "model"
    assert result.text == "За тариф взимается абонплата 313 ₽."
    assert len(requests) == 1
