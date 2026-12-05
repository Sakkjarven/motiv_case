"""Тесты SS-2: диалоги в SQLite с проверкой владельца."""
from __future__ import annotations

import asyncio
import pathlib
import sys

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
