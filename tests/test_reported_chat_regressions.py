"""Reported subscriber phrases exercised through the HTTP API in both chat modes."""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from agent import chat_scenarios, dialog_turn, main
from agent.db import Database
from agent.intent_classifier import IntentClassifier
from agent.model_client import Completion
from agent.session_routes import COOKIE_NAME
from agent.sessions import SessionStore


ORIGIN = "http://localhost:3000"
NOW = datetime(2026, 12, 5, 15, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parents[1] / "agent/tests/fixtures/profile_restriction.json"


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def move(amount, stamp, *, row_id, label):
    return {"id": row_id, "type": "fee", "price": amount, "date": stamp, "name": label}


def event_text(events):
    # Check subscriber-visible fields without conflating the opaque replies with what is displayed.
    return " ".join(
        event.get("text", "") + " " + event.get("title", "") + " "
        + " ".join(f"{row['label']} {row['value']}" for row in event.get("rows", []))
        for event in events
    )


def buttons(events):
    return [button for event in events for button in event.get("buttons", [])]


@pytest_asyncio.fixture(params=["legacy", "v2"])
async def chat(request, monkeypatch, tmp_path):
    profile = json.loads(FIXTURE.read_text(encoding="utf-8"))
    profile["detalization"] = {"operations": [
        move(40, "2026-12-04T11:00:00", row_id=4, label="Первая услуга"),
        move(25, "2026-12-04T10:00:00", row_id=3, label="Вторая услуга"),
        move(0, "2026-12-04T12:00:00", row_id=5, label="Бесплатное событие"),
        move(313, "2026-11-20T00:00:00", row_id=2, label="Плата за тариф"),
        move(18, "2026-10-19T13:00:00", row_id=1, label="Междугородний звонок"),
    ]}
    articles = [
        {"article_id": 41, "title": "Роуминг", "text": "Рекомендовать оператору: звонки стоят 999 ₽ за минуту."},
        {"article_id": 42, "title": "Роуминг", "text": "В роуминге действуют отдельные условия оплаты звонков."},
    ]
    reads = []
    queries = []
    database = Database(tmp_path / "chat.db")

    class Stand:
        async def read_profile(self):
            reads.append("profile")
            return profile

        async def search_kb(self, topic):
            return articles

        async def search_evidence_kb(self, query):
            queries.append(query)
            return articles

    @asynccontextmanager
    async def open_reads(_base, auth):
        assert auth == "Bearer fixture-token"
        yield Stand()

    async def model(*_args, **_kwargs):
        # Even a valid model rejection must leave unambiguous supported clauses intact.
        return Completion('{"scope":"off_topic","act":"off_topic","requests":[]}', "fixture", 0, None)

    monkeypatch.setattr(main, "complete", model)
    monkeypatch.setattr(main, "classifier", IntentClassifier(use_llm=False))
    monkeypatch.setattr(main, "open_stand_reads", open_reads)
    for module in (main, dialog_turn, chat_scenarios):
        monkeypatch.setattr(module, "datetime", FixedClock)
    monkeypatch.setenv("CHAT_DIALOG_V2", "1" if request.param == "v2" else "0")

    app = main.create_app(db=database, cookie_secure=False)
    owner = await SessionStore(database).create("subscriber", "fixture-token", None, 1000)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
            cookies={COOKIE_NAME: owner.id}, headers={"Origin": ORIGIN},
        ) as client:
            response = await client.post("/api/conversations", json={})
            assert response.status_code == 200
            chat_id = response.json()["id"]

            async def send(text):
                before = len(reads)
                result = await client.post("/api/chat", json={"conversation_id": chat_id, "message": text})
                assert result.status_code == 200
                events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")]
                assert events[0]["type"] == "status"
                assert all(event["type"] != "error" for event in events), events
                assert len(reads) - before <= 1
                return events

            async def reopen():
                response = await client.get(f"/api/conversations/{chat_id}")
                assert response.status_code == 200
                return response.json()["messages"]

            yield SimpleNamespace(send=send, reopen=reopen, profile=profile, queries=queries, articles=articles)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_tariff_name_fee_and_followup(chat):
    for text in ("Сколько стоит мой тариф?", "Какой у меня тариф?", "А сколько он стоит?", "А сколько он стоит?"):
        result = event_text(await chat.send(text))
        assert "Свой тариф Свердловская" in result and "313,00 ₽" in result
        await chat.reopen()


@pytest.mark.asyncio
async def test_two_yesterday_phrasings_and_following_month(chat):
    for phrase in ("Были ли вчера списания?", "За что списали вчера?"):
        result = event_text(await chat.send(phrase))
        assert "04.12.2026" in result and "40,00 ₽" in result and "25,00 ₽" in result
        assert "20.12.2026" not in result and "Бесплатное событие" not in result

    result = event_text(await chat.send("Покажи списания за ноябрь"))
    assert "20.11.2026" in result and "313,00 ₽" in result
    assert "25,00 ₽" not in result and "20.12.2026" not in result

    for phrase in ("Покажи дату моего следующего списания в текущем месяце", "Когда будет следующее списание?"):
        result = event_text(await chat.send(phrase))
        assert "20.12.2026" in result and "20.11.2026" not in result

    chat.profile["detalization"]["operations"] = []
    result = event_text(await chat.send("Были ли вчера списания?"))
    assert "04.12.2026" in result and "нет" in result
    del chat.profile["detalization"]
    result = event_text(await chat.send("За что списали вчера?"))
    assert "Детализация недоступна" in result and "20.12.2026" not in result


@pytest.mark.asyncio
async def test_select_one_debit_and_distinguish_last_from_previous(chat):
    latest = event_text(await chat.send("Покажи последнее платное списание"))
    previous = event_text(await chat.send("Покажи предпоследнее платное списание"))
    assert "40,00 ₽" in latest and "25,00 ₽" not in latest
    assert "25,00 ₽" in previous and "40,00 ₽" not in previous
    openings = [button for button in buttons(await chat.send("За что списали вчера?"))
                if button["label"] == "Разобрать списание"]
    assert len(openings) == 2 and openings[0]["text"] != openings[1]["text"]
    chat.profile["detalization"]["operations"].insert(
        0, move(99, "2026-12-04T13:00:00", row_id=99, label="Новая строка"),
    )
    selected = event_text(await chat.send(openings[1]["text"]))
    assert "Вторая услуга" in selected and "25,00 ₽" in selected and "99,00 ₽" not in selected
    await chat.reopen()
    followup = event_text(await chat.send("А за что?"))
    assert "Вторая услуга" in followup and "99,00 ₽" not in followup


@pytest.mark.asyncio
async def test_roaming_conversation_and_rates_require_matching_evidence(chat):
    assert "стран" in event_text(await chat.send("Я планирую путешествие")).casefold()
    assert "звонк" in event_text(await chat.send("В Турцию")).casefold()
    result = event_text(await chat.send("А звонки сколько стоят?"))
    assert "Турц" in result
    assert "не подтверждена" in result or "не удалось подтвердить" in result.casefold()
    assert "Роуминг на вашем номере" in result and "Подключена" in result
    assert "999" not in result and "Рекомендовать" not in result
    assert chat.queries[-1].destination == "Турция" and chat.queries[-1].aspect == "calls"

    chat.articles.append({"article_id": 43, "title": "Роуминг в Турции", "aspect": "calls",
                          "text": "В Турции входящие звонки стоят 35,60 ₽ за минуту."})
    assert "звонк" in event_text(await chat.send("Поездка в Турцию")).casefold()
    assert "35,60 ₽/мин" in event_text(await chat.send("А звонки сколько стоят?"))


@pytest.mark.asyncio
async def test_services_and_the_two_composite_questions(chat):
    composite = event_text(await chat.send("Не работает интернет и хочу узнать свой тариф"))
    assert "ограничен" in composite.casefold() and "Свой тариф Свердловская" in composite and "313,00 ₽" in composite

    for text in ("Подключи 3 ГБ", "Добавь интернет", "Добавить в интернет"):
        result = await chat.send(text)
        assert "230,00 ₽" in event_text(result)
        actions = [button for button in buttons(result) if button["kind"] == "service"]
        assert [(action["service_id"], action["action"]) for action in actions] == [(1740, "activate")]

    result = event_text(await chat.send("Какие услуги у меня есть?"))
    assert "Мобильный интернет" in result and "Роуминг" in result
    for target, service_id in (("Роуминг", 5), ("Мобильный интернет", 1244)):
        result = await chat.send(f"Отключить услугу «{target}»")
        assert any(action.get("service_id") == service_id and action.get("action") == "deactivate"
                   for action in buttons(result))
        assert "проинформировать" not in event_text(result)

    result = await chat.send("Верните платёж и отключите подписку")
    assert "Возврат платежа проверяет оператор" in event_text(result)
    assert not any(event["type"] == "handoff" for event in result)
    assert "Роуминг" in {action["label"] for action in buttons(result)}
    assert any(action.get("text") == "Соедините с оператором" for action in buttons(result))


@pytest.mark.asyncio
async def test_network_reports_and_typo(chat):
    assert "ограничен" in event_text(await chat.send("инет непашит")).casefold()
    slow = event_text(await chat.send("Интернет есть, но всё грузит по минуте")).casefold()
    assert "скорост" in slow and "медлен" in slow
    assert "нет сети" in event_text(await chat.send("Я перезагрузила телефон, но сеть всё равно не работает"))
    result = await chat.send("Нет сети")
    assert "авиарежим" in event_text(result).casefold()
    assert not any(event["type"] == "handoff" for event in result)
