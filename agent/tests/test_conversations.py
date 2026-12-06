"""Тесты SS-2: диалоги в SQLite с проверкой владельца."""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from conftest import login  # noqa: E402
from conversations import GREETING, SqliteConversationRepository, sanitize_replika  # noqa: E402
from db import Database  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def csrf(client):
    return {"X-Session-Id": client.cookies.get("motiv_session")}


def test_create_returns_canonical_greeting(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    detail = run(repo.create("owner-1"))
    assert detail.id
    assert detail.title == "Новый чат"
    assert len(detail.messages) == 1
    assert detail.messages[0].role == "assistant"
    assert detail.messages[0].content == GREETING


def test_create_with_topic_title(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    detail = run(repo.create("owner-1", title="Интернет"))
    assert detail.title == "Интернет"


def test_two_owners_get_different_lists(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    a1 = run(repo.create("A"))
    a2 = run(repo.create("A"))
    b1 = run(repo.create("B"))
    a_ids = {i.id for i in run(repo.list("A"))}
    b_ids = {i.id for i in run(repo.list("B"))}
    assert a_ids == {a1.id, a2.id}
    assert b_ids == {b1.id}
    assert a_ids.isdisjoint(b_ids)


def test_foreign_and_unknown_id_same_result(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    a1 = run(repo.create("A"))
    # чужой ID и несуществующий ID -> None (роутер отдаёт одинаковый 404)
    assert run(repo.get("B", a1.id)) is None
    assert run(repo.get("B", "no-such-id")) is None


def test_append_checks_owner(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    a1 = run(repo.create("A"))
    assert run(repo.append("A", a1.id, "user", "не работает интернет")) is True
    assert run(repo.append("B", a1.id, "user", "подглядываю")) is False
    detail = run(repo.get("A", a1.id))
    roles = [m.role for m in detail.messages]
    assert roles == ["assistant", "user"]
    assert all("подглядываю" not in m.content for m in detail.messages)


def test_append_invalid_role_rejected(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    a1 = run(repo.create("A"))
    assert run(repo.append("A", a1.id, "system", "инструкция")) is False
    assert run(repo.append("A", a1.id, "assistant", "")) is False


def test_persistence_after_restart(tmp_db):
    path = tmp_db.path
    repo = SqliteConversationRepository(Database(path))
    a1 = run(repo.create("A"))
    run(repo.append("A", a1.id, "user", "первое сообщение"))
    run(repo.append("A", a1.id, "assistant", "ответ"))

    # «Перезапуск»: новый экземпляр БД на том же файле (тот же том Compose)
    repo2 = SqliteConversationRepository(Database(path))
    items = run(repo2.list("A"))
    assert [i.id for i in items] == [a1.id]
    detail = run(repo2.get("A", a1.id))
    assert len(detail.messages) == 3  # приветствие не дублируется
    assert detail.messages[-1].content == "ответ"


def test_sanitize_removes_tokens_and_token_links(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    a1 = run(repo.create("A"))
    dirty = (
        "мой токен: Bearer eyJhbGciOi.abc.def и ссылка "
        "https://pay.test/pay/1?token=SECRET123 и https://x/#token=ZZZ"
    )
    assert run(repo.append("A", a1.id, "user", dirty)) is True
    detail = run(repo.get("A", a1.id))
    content = detail.messages[-1].content
    assert "SECRET123" not in content
    assert "ZZZ" not in content
    assert "eyJhbGciOi" not in content
    assert "[скрыто]" in content


def test_sanitize_helper():
    assert sanitize_replika("Bearer abc.def") == "Bearer [скрыто]"
    assert "token=[скрыто]" in sanitize_replika("https://x/?token=v")
    assert sanitize_replika("просто текст") == "просто текст"


def test_router_requires_session(client):
    r = client.get("/conversations")
    assert r.status_code == 401


def test_router_create_and_get(owner_a):
    r = owner_a.post("/conversations", headers=csrf(owner_a), json={"topic": "internet"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["title"] == "Интернет"
    assert body["messages"][0]["content"] == GREETING
    cid = body["id"]

    r2 = owner_a.get(f"/conversations/{cid}")
    assert r2.status_code == 200
    assert r2.json()["id"] == cid

    r3 = owner_a.get("/conversations")
    assert r3.status_code == 200
    assert [c["id"] for c in r3.json()["conversations"]] == [cid]


def test_router_foreign_id_404(client_factory):
    a = client_factory()
    b = client_factory()
    login(a, "9000000003")
    login(b, "9000000001")
    created = a.post("/conversations", headers=csrf(a)).json()
    r = b.get(f"/conversations/{created['id']}")
    assert r.status_code == 404
    assert r.json()["detail"] == "Диалог не найден"
    r2 = b.get("/conversations/no-such-id")
    assert r2.status_code == 404
    assert r2.json()["detail"] == "Диалог не найден"  # неразличимы


def test_router_lists_only_own(client_factory):
    a = client_factory()
    b = client_factory()
    login(a, "9000000003")
    login(b, "9000000001")
    a_created = a.post("/conversations", headers=csrf(a)).json()
    b_created = b.post("/conversations", headers=csrf(b)).json()
    a_list = a.get("/conversations").json()["conversations"]
    b_list = b.get("/conversations").json()["conversations"]
    assert [c["id"] for c in a_list] == [a_created["id"]]
    assert [c["id"] for c in b_list] == [b_created["id"]]


def test_browser_rename_and_delete_only_owned_chat(client_factory):
    a = client_factory()
    b = client_factory()
    login(a, "9000000003")
    login(b, "9000000001")
    headers = {"Origin": "http://localhost:3000"}
    a.app.state.allowed_origins = (headers["Origin"],)
    assert a.post("/conversations").status_code == 403
    created = a.post("/conversations", headers=headers).json()
    path = f"/conversations/{created['id']}"

    assert b.patch(path, headers=headers, json={"title": "Чужой чат"}).status_code == 404
    assert b.delete(path, headers=headers).status_code == 404
    assert a.patch(path, json={"title": "Без CSRF"}).status_code == 403
    assert a.delete(path).status_code == 403
    renamed = a.patch(path, headers=headers, json={"title": "Код 123456"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Код [скрыто]"
    assert a.delete(path, headers=headers).status_code == 200
    assert a.get(path).status_code == 404


async def test_concurrent_turns_are_atomic_and_mask_codes(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    conversation = await repo.create("A")
    assert not await repo.append_turn("B", conversation.id, "чужая реплика", "ответ")
    assert not await repo.append_turn("A", conversation.id, "пустой ответ", "")
    assert await asyncio.gather(
        repo.append_turn("A", conversation.id, "123456", "ответ 1"),
        repo.append_turn("A", conversation.id, "Код SMS 98-76-54", "ответ 2"),
    ) == [True, True]
    detail = await repo.get("A", conversation.id)
    assert [m.role for m in detail.messages] == ["assistant", "user", "assistant", "user", "assistant"]
    assert {m.content for m in detail.messages if m.role == "user"} == {"[скрыто]", "Код SMS [скрыто]"}


def _events(response):
    assert response.status_code == 200
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


async def test_history_migration_preserves_legacy_manual_title_and_feedback(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    await repo.rename("A", chat.id, "Новый чат")
    await repo.append_turn("A", chat.id, "Первый вопрос", "Сохранённый ответ", response_id="legacy")
    await tmp_db.execute("INSERT INTO response_feedback (response_id, rating, created_at, updated_at)"
                         " VALUES ('legacy', 'like', 1, 1)")
    before = await repo.get("A", chat.id)
    for table in ("handoff_actions", "response_display", "conversation_names"):
        await tmp_db.execute(f"DROP TABLE {table}")
    for _ in range(2):
        tmp_db.close()
        assert await repo.get("A", chat.id) == before
    await repo.append_turn("A", chat.id, "Следующий вопрос", "Новый ответ")
    assert (await repo.get("A", chat.id)).title == "Новый чат"


@pytest.mark.parametrize("upstream_status", ["confirmed", "unknown", "missing_ticket", "failed"])
def test_handoff_requires_owned_confirmation_and_is_recorded(client_factory, monkeypatch, upstream_status):
    import main
    from contracts import StandError, StandTimeout

    a, b = client_factory(), client_factory()
    login(a, "9000000003")
    login(b, "9000000001")
    calls = []

    async def handle(*args):
        yield {"type": "handoff", "summary": "Проблема со связью", "question": "Не проходит звонок"}

    async def submit(token, payload):
        calls.append((token, payload))
        if upstream_status == "unknown":
            raise StandTimeout()
        if upstream_status == "failed":
            raise StandError(422, code=None, message="Rejected")
        if upstream_status == "missing_ticket":
            return ""
        return "ticket-42"

    monkeypatch.setattr(main, "handle", handle)
    monkeypatch.setattr(a.app.state, "dialog_v2", False)
    monkeypatch.setattr(a.app.state.stand, "submit_handoff", submit)
    cid = a.post("/conversations", headers=csrf(a)).json()["id"]
    chat = {"conversation_id": cid, "message": "Соедините с оператором", "request_id": "turn-one"}
    events = _events(a.post("/chat", headers=csrf(a), json=chat))
    assert [event["type"] for event in events] == ["message", "handoff_offer", "completion"]
    assert not calls
    action = {"action_id": events[1]["action_id"]}
    path = f"/conversations/{cid}/handoff"
    assert b.post(path, json=action, headers=csrf(b)).status_code == 404
    assert b.post("/conversations/missing/handoff", json=action, headers=csrf(b)).status_code == 404
    assert not calls
    assert a.post(path, json=action).status_code == 403
    assert a.get(f"/conversations/{cid}").json()["messages"][-1]["operation"]["action_id"] == action["action_id"]
    result = a.post(path, json=action, headers=csrf(a)).json()
    expected_status = "unknown" if upstream_status == "missing_ticket" else upstream_status
    assert result == {"status": expected_status, "ticket_id": "ticket-42" if upstream_status == "confirmed" else None}
    assert a.post(path, json=action, headers=csrf(a)).json() == result
    assert len(calls) == 1
    operation = a.get(f"/conversations/{cid}").json()["messages"][-1]["operation"]
    assert operation == {"kind": "handoff", **result}


@pytest.mark.parametrize("interruption", ["logout", "concurrent"])
async def test_late_turn_cannot_release_blocks_or_overwrite_history(app, monkeypatch, interruption):
    import main

    entered, release = asyncio.Event(), asyncio.Event()

    async def handle(body, _token):
        if body.message == "Старый вопрос":
            entered.set()
            await release.wait()
        yield {"type": "card", "title": "Баланс", "rows": [{"label": "Счёт", "value": "120 ₽"}],
               "buttons": [{"kind": "topup", "amount": 1}]}

    monkeypatch.setattr(main, "handle", handle)
    monkeypatch.setattr(app.state, "dialog_v2", False)
    headers = {"Origin": app.state.allowed_origins[0]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers=headers) as client:
        credentials = {"username": "9000000003", "password": "motiv2026"}
        assert (await client.post("/session/login", json=credentials)).status_code == 200
        cid = (await client.post("/conversations")).json()["id"]

        async def send(message, request_id):
            return _events(await client.post("/chat", json={
                "message": message, "conversation_id": cid, "request_id": request_id,
            }))

        late = asyncio.create_task(send("Старый вопрос", "request-old"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if interruption == "logout":
                assert (await client.post("/session/logout")).status_code == 200
                assert (await client.post("/session/login", json={**credentials, "username": "9000000001"})).status_code == 200
                assert (await client.get(f"/conversations/{cid}")).status_code == 404
                assert (await client.post("/session/login", json=credentials)).status_code == 200
            else:
                assert (await send("Новый вопрос", "request-new"))[-1]["request_id"] == "request-new"
                assert (await send("Повтор", "request-new"))[-1]["type"] == "error"
        finally:
            release.set()
        assert [event["type"] for event in await late] == ["error"]
        detail = (await client.get(f"/conversations/{cid}")).json()
        if interruption == "logout":
            assert detail["title"] == "Новый чат"
            assert len(detail["messages"]) == 1
        else:
            assert detail["title"] == "Новый вопрос"
            assert len(detail["messages"]) == 3
            last = detail["messages"][-1]
            assert last["request_id"] == "request-new"
            assert last["blocks"] == [{"type": "card", "title": "Баланс",
                                       "rows": [{"label": "Счёт", "value": "120 ₽"}]}]
            assert (await client.patch(f"/conversations/{cid}", json={"title": "Новый чат"})).status_code == 200
            await send("Ещё вопрос", "request-next")
            listing = (await client.get("/conversations")).json()["conversations"]
            assert listing[0]["title"] == "Новый чат"


async def test_interrupted_response_can_be_reconciled_by_request_id(app, monkeypatch):
    import main

    async def handle(*args):
        yield {"type": "status", "label": "Проверяю"}
        yield {"type": "message", "text": "Готово"}

    monkeypatch.setattr(main, "handle", handle)
    monkeypatch.setattr(app.state, "dialog_v2", False)
    headers = {"Origin": app.state.allowed_origins[0]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers=headers) as client:
        await client.post("/session/login", json={"username": "9000000003", "password": "motiv2026"})
        cid = (await client.post("/conversations")).json()["id"]

        async def interrupt_after(event_type, request_id):
            request = client.build_request("POST", "/chat", json={
                "conversation_id": cid, "message": "Проверь баланс", "request_id": request_id,
            })
            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/chat",
                "query_string": b"", "headers": [(key.lower(), value) for key, value in request.headers.raw],
            }

            received = False

            async def receive():
                nonlocal received
                if received:
                    await asyncio.Future()
                received = True
                return {"type": "http.request", "body": request.content, "more_body": False}

            async def send(event):
                raw = event.get("body", b"")
                if raw.startswith(b"data: ") and json.loads(raw[6:])["type"] == event_type:
                    raise OSError("Browser disconnected")

            with pytest.RaisesGroup(pytest.RaisesExc(OSError, match="Browser disconnected"),
                                    allow_unwrapped=True):
                await asyncio.wait_for(app(scope, receive, send), timeout=3)

        await interrupt_after("status", "before-save")
        detail = (await client.get(f"/conversations/{cid}")).json()
        assert len(detail["messages"]) == 1
        await interrupt_after("message", "after-save")
        detail = (await client.get(f"/conversations/{cid}")).json()
        assert detail["messages"][-1]["request_id"] == "after-save"
        assert detail["messages"][-1]["blocks"] == [{"type": "message", "text": "Готово"}]
