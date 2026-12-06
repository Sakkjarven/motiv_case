"""Questions seen in the WebView, through the V2 route and the real evidence adapter."""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio

from agent import main
from agent.answer_composer import compose_answer
from agent.chat_evidence import collect_evidence
from agent.db import Database
from agent.dialog_turn import DialogPorts
from agent.model_client import Completion
from agent.session_routes import COOKIE_NAME
from agent.sessions import SessionStore
from eval.acceptance import base_profile


NOW = datetime(2026, 12, 6, 10, tzinfo=timezone.utc)
ORIGIN = {"Origin": "http://localhost:3000"}
GENERIC = "Я сверил данные по вашему запросу. Напишите, если нужна помощь."
FREE_SUBSCRIPTIONS_QUESTION = "Что незаметно съедает понемногу со счёта?"
SERVICE_PRICE_QUESTION = "Почём Гороскоп дня?"


def service_decision(*, view=None, intent=None, service_name=None):
    return {"topic": "services", "intent": intent, "refers_to": None, "needs_articles": False, "slots": {
        "destination": None, "charge_ordinal": None, "day": None, "symptom": None, "aspect": None,
        "service_name": service_name, "step_result": None, "service_view": view,
    }}


@pytest_asyncio.fixture
async def chat(monkeypatch, tmp_path, request):
    snapshot = base_profile()
    snapshot["regional_restriction"] = True
    if getattr(request, "param", None) == "cooldown":
        snapshot["regional_restriction"] = False
        snapshot["billing"]["services"]["service"].append({"id": 2208, "is_blocked": False})
    snapshot["billing"]["tariff"] = {"tariffPlan": {"name": "Свой тариф Свердловская"}}
    snapshot["roaming"]["charge_date"] = "2027-01-20"
    snapshot["detalization"] = {"operations": [
        {"type": "fee", "date": "2026-12-05T05:30:00", "name": "Последняя услуга", "price": "28"},
        {"type": "fee", "date": "2026-11-18T10:00:00", "name": "Услуга в ноябре", "price": "15"},
        {"type": "fee", "date": "2025-11-08T10:00:00", "name": "Услуга год назад", "price": "99"},
    ]}
    snapshot["available_services"] = [
        {"id": service_id, "name": name, "price_rub": rate, "period": "в сутки",
         "conditions": "Оплата ежедневно", "is_active": True, "can_activate": False, "can_deactivate": True}
        for service_id, name, rate in [(2101, "Мелодия вместо гудка", 3), (2102, "Гороскоп дня", 15)]
    ]
    snapshot["available_services"].append({
        "id": 2103, "name": "Тестовая подписка", "price_rub": 10, "period": "в месяц",
        "conditions": "Оплата раз в месяц", "is_active": False, "can_activate": True, "can_deactivate": False,
    })
    responses = []
    calls = []

    class Reads:
        async def read_profile(self):
            calls.append("profile")
            return snapshot

        async def search_evidence_kb(self, query):
            calls.append((query.topic, query.destination, query.aspect))
            return []

    @asynccontextmanager
    async def open_reads(_url, _bearer):
        yield Reads()

    async def model(messages, **_kwargs):
        payload = json.loads(messages[-1]["content"])
        if "allowed_intents" in payload:
            calls.append("understanding")
            draft = {"scope": "motiv", "act": "new_request", "requests": []}
            if payload["text"] == FREE_SUBSCRIPTIONS_QUESTION:
                draft["requests"] = [service_decision(view="paid_subscriptions"), {
                    **service_decision(), "topic": "charges", "refers_to": "unknown_operation",
                }]
            elif payload["text"] == SERVICE_PRICE_QUESTION:
                draft["requests"] = [service_decision(intent="deactivate_service", service_name="Гороскоп дня")]
        else:
            calls.append("draft")
            draft = {"text": responses.pop(0) if responses else GENERIC, "article_ids": []}
        return Completion(json.dumps(draft, ensure_ascii=False), "fixture", 0, None)

    async def evidence(understanding, context, *, stand, now):
        return await collect_evidence(understanding, context, stand=stand, now=NOW)

    monkeypatch.setenv("CHAT_DIALOG_V2", "1")
    monkeypatch.setattr(main, "open_stand_reads", open_reads)
    database = Database(tmp_path / "accuracy.db")
    owner = await SessionStore(database).create("subscriber", "fixture-token", None, 1000)
    app = main.create_app(db=database, dialog_ports=DialogPorts(model, evidence, compose_answer), cookie_secure=False)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     cookies={COOKIE_NAME: owner.id}, headers=ORIGIN) as client:
            created = await client.post("/api/conversations", json={})
            assert created.status_code == 200
            conversation_id = created.json()["id"]

            async def send(text):
                calls.clear()
                response = await client.post("/api/chat", json={"conversation_id": conversation_id, "message": text})
                assert response.status_code == 200
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                assert [events[0]["type"], events[-1]["type"]] == ["status", "completion"]
                assert calls.count("profile") <= 1
                assert calls.count("understanding") + calls.count("draft") <= 2
                return events

            yield send, responses, calls
    finally:
        database.close()


def message(events):
    return next(event["text"] for event in events if event["type"] == "message")


def charge_amounts(events):
    return [row["value"] for event in events if event["type"] == "card" for row in event["rows"]
            if row["label"] == "Сумма списания"]


@pytest.mark.asyncio
async def test_tariff_rejects_empty_drafts_and_keeps_good_model_wording(chat):
    send, responses, calls = chat
    result = await send("Сколько стоит мой тариф?")
    assert "Свой тариф Свердловская" in message(result) and "313,00 ₽" in message(result)
    assert GENERIC not in message(result)
    assert calls == ["understanding", "profile", "draft"]

    responses.append("Абонплата — {{subscription_fee}}. Ваш тариф называется «{{tariff_name}}».")
    result = await send("Сколько стоит мой тариф?")
    assert message(result) == "Абонплата — 313,00 ₽. Ваш тариф называется «Свой тариф Свердловская»."


@pytest.mark.asyncio
async def test_mixed_request_keeps_diagnosis_and_tariff_in_the_same_reply(chat):
    send, responses, _ = chat
    responses.append("Проверка интернета показала следующее. {{internet_diagnosis}}")
    result = await send("Не работает интернет и хочу узнать свой тариф")
    text = message(result)
    assert all(value in text for value in ("ограничение", "Свой тариф Свердловская", "313,00 ₽"))


@pytest.mark.asyncio
async def test_month_and_day_selectors_do_not_leak_into_each_other(chat):
    send, _, _ = chat
    november = await send("Покажи списания за ноябрь")
    assert "ноябрь 2026 года" in message(november)
    assert charge_amounts(november) == ["15,00 ₽"]
    earlier = await send("А за ноябрь 2025?")
    assert charge_amounts(earlier) == ["99,00 ₽"]
    yesterday = await send("А вчера?")
    assert charge_amounts(yesterday) == ["28,00 ₽"]
    today = await send("Были ли сегодня списания?")
    assert "нет платных списаний" in message(today)
    assert not charge_amounts(today)


@pytest.mark.asyncio
async def test_billing_month_does_not_replace_the_next_charge_date(chat):
    send, _, _ = chat
    result = await send("Когда следующее списание в этом месяце?")
    assert "20.01.2027" in message(result) and "за пределами запрошенного периода" in message(result)
    next_charge = await send("Покажи следующее списание")
    assert "20.01.2027" in message(next_charge)
    assert "за пределами запрошенного периода" not in message(next_charge)


@pytest.mark.asyncio
async def test_roaming_followup_reports_unavailable_price_instead_of_generic_draft(chat):
    send, _, calls = chat
    assert "стран" in message(await send("Планирую путешествие"))
    await send("В Турцию")
    result = await send("А звонки сколько стоят?")
    assert "Стоимость звонков" in message(result) and "не подтверждена" in message(result)
    assert ("roaming", "Турция", "calls") in calls


@pytest.mark.asyncio
async def test_georgia_price_and_both_aspects_keep_the_country(chat):
    send, _, calls = chat
    result = await send("Сколько стоит роуминг в Грузии?")
    assert ("roaming", "Грузия", "calls") in calls
    assert "не подтверждена" in message(result) and "стране вы хотите" not in message(result)
    await send("А сколько стоит роуминг?")
    assert ("roaming", "Грузия", "calls") in calls
    result = await send("Звонки и СМС и разные виды")
    assert ("roaming", "Грузия", "calls") in calls and ("roaming", "Грузия", "sms") in calls
    assert "Стоимость звонков" in message(result) and "Стоимость SMS" in message(result)
    assert sum(event["type"] == "handoff_offer" for event in result) == 1
    await send("Грузия")
    assert ("roaming", "Грузия", "calls") in calls


@pytest.mark.asyncio
async def test_compound_complaint_answers_internet_and_subscriptions_and_offers_refund_review(chat):
    send, _, calls = chat
    await send("Какой у меня тариф?")
    result = await send("Вы че там офигели?? Вчера закинул 500р седня уже минус, инет еле ползает "
                        "в Сочи вообще не грузит ничего!! Верните бабки и отключите все платные "
                        "подписки срочно иначе уйду к другому оператору")
    assert calls.count("profile") == 1
    assert "возврата платежа" in message(result)
    assert "ограничение мобильного интернета" in message(result).lower()
    assert any("Мелодия вместо гудка" in button.get("label", "") for event in result
               for button in event.get("buttons", []))
    (offer,) = [event for event in result if event["type"] == "handoff_offer"]
    assert "инет еле ползает" in offer["question"]
    assert result[-1]["outcome"] == "needs_input"


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", ["cooldown"], indirect=True)
async def test_sms_followup_offers_one_escalation_question_without_transferring_the_chat(chat):
    send, _, calls = chat
    assert "охлаждения" in message(await send("Почему не работает интернет?"))
    await send("Я прошёл проверку по SMS, но интернет всё равно не работает")
    failed = await send("Ссылка из SMS не открывается. Что мне теперь делать?")
    text = message(failed)
    assert "ссылка из SMS" in text and text.count("?") == 1
    assert sum(event["type"] == "handoff_offer" for event in failed) == 1
    assert not any(event["type"] == "handoff" for event in failed)
    assert calls.count("profile") == 1
    prepared = await send("Да")
    (offer,) = [event for event in prepared if event["type"] == "handoff_offer"]
    assert offer["summary"].count("Абонент сообщил, что прошёл проверку") == 1
    assert "Результат проверки из SMS" not in offer["summary"]


@pytest.mark.asyncio
async def test_model_understands_an_unmatched_service_query_and_can_choose_the_relevant_fact(chat):
    send, responses, calls = chat
    responses.append("Из ежедневных доплат обратите внимание на эту подписку: {{paid_subscription_2102}}.")
    result = await send(FREE_SUBSCRIPTIONS_QUESTION)
    assert message(result) == "Из ежедневных доплат обратите внимание на эту подписку: Гороскоп дня — 15,00 ₽, в сутки."
    assert any(event.get("title") == "Подключённые платные подписки" for event in result)
    assert not charge_amounts(result)
    assert calls == ["understanding", "profile", "draft"]


@pytest.mark.asyncio
async def test_selected_subscription_cannot_lend_its_price_to_another(chat):
    send, responses, _ = chat
    responses.append("Мелодия вместо гудка стоит {{paid_subscription_2102}}.")
    result = await send(FREE_SUBSCRIPTIONS_QUESTION)
    assert message(result) == "Мелодия вместо гудка — 3,00 ₽, в сутки."


@pytest.mark.asyncio
async def test_recurring_costs_fall_back_to_the_subscription_view_even_without_the_model(chat):
    send, _, _ = chat
    result = await send("Что у меня тянет деньги каждый день, кроме тарифа?")
    card = next(event for event in result if event.get("title") == "Подключённые платные подписки")
    assert {row["value"] for row in card["rows"]} == {"3,00 ₽, в сутки", "15,00 ₽, в сутки"}


@pytest.mark.asyncio
async def test_can_connect_question_lists_available_subscriptions_after_viewing_active_ones(chat):
    send, _, _ = chat
    await send("Что у меня тянет деньги каждый день, кроме тарифа?")
    result = await send("Какие платные подписки можно подключить?")
    card = next(event for event in result if event.get("title") == "Доступные платные подписки")
    assert card["rows"] == [{"label": "Тестовая подписка", "value": "10,00 ₽, в месяц"}]


@pytest.mark.asyncio
async def test_an_informational_service_question_does_not_inherit_the_models_action(chat):
    send, _, _ = chat
    result = await send(SERVICE_PRICE_QUESTION)
    assert any(event.get("title") == "Гороскоп дня" for event in result)
    assert all(button["kind"] != "service" for event in result for button in event.get("buttons", ()))


@pytest.mark.asyncio
async def test_read_only_subscription_question_and_selection_direction(chat):
    send, _, _ = chat
    events = await send("Не отключай подписку, покажи стоимость подключённых подписок")
    assert any(e.get("title") == "Подключённые платные подписки" for e in events)
    assert not [b for e in events for b in e.get("buttons", []) if b["kind"] in {"service", "reply"}]
    await send("Подключить услугу")
    events = await send("Выбираю «Тестовая подписка»")
    buttons = [b for e in events for b in e.get("buttons", []) if b["kind"] == "service"]
    assert [(b["action"], b["service_id"]) for b in buttons] == [("activate", 2103)]
