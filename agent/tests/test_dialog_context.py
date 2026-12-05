"""Context lane: temporary SQLite only, no model/network or neighboring code."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import sqlite3
import threading

import pytest

from conversations import (
    CONTEXT_CHAR_BUDGET, SqliteConversationRepository,
)
from db import Database
from dialog_contracts import (
    Check, ContextMessage, Fact, Focus, Pending, SaveTurn, Slots, TurnContext,
)


def slots(**updates):
    return Slots(**{**dict.fromkeys(Slots.model_fields, None), **updates})


def state(revision=1):
    return TurnContext(
        revision=revision,
        focus=Focus(id="trip_1", topic="roaming", slots=slots(destination="Турция", aspect="calls")),
        pending=Pending(id="ask_1", kind="destination", question="В какую страну вы едете?"),
        checks=[Check(label="Настройка APN", result="Абонент сообщил: не помогло", source="user_report")],
        fact_refs=[Fact(id="balance", kind="balance", label="Баланс", display_value="120 ₽",
                        source="profile", as_of=datetime(2026, 12, 5, tzinfo=timezone.utc))],
    )


def command(cid, revision=0, response_id="answer_1", owner="A", context=None, **updates):
    data = dict(owner_id=owner, conversation_id=cid, revision=revision,
                user_text="В Турцию", assistant_text="Уточните, нужны звонки или интернет?",
                response_id=response_id, outcome="needs_input", context=context or state(revision + 1))
    data.update(updates)
    return SaveTurn(**data)


async def test_load_new_and_unknown_context(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    initial = await repo.load_context("A", chat.id)
    assert initial.version == 1 and initial.revision == 0
    assert initial.focus is None and initial.pending is None
    assert [m.role for m in initial.history] == ["assistant"]
    assert await repo.load_context("B", chat.id) is None
    assert await repo.load_context("A", "unknown") is None


async def test_state_and_both_roles_survive_reopening(tmp_path):
    path = tmp_path / "context.db"
    db = Database(path)
    repo = SqliteConversationRepository(db)
    chat = await repo.create("A")
    assert await repo.append_dialog_turn(command(chat.id))
    db.close()
    reopened = Database(path)
    try:
        repo = SqliteConversationRepository(reopened)
        loaded = await repo.load_context("A", chat.id)
        assert loaded.revision == 1
        assert loaded.focus.slots.destination == "Турция"
        assert loaded.pending.id == "ask_1" and loaded.pending.kind == "destination"
        assert loaded.checks[0].source == "user_report"
        assert loaded.fact_refs[0].as_of == datetime(2026, 12, 5, tzinfo=timezone.utc)
        assert [m.role for m in loaded.history] == ["assistant", "user", "assistant"]
        detail = await repo.get("A", chat.id)
        assert detail.messages[-1].response_id == "answer_1"
        assert not detail.messages[-1].feedback_eligible
    finally:
        reopened.close()


async def test_preexisting_database_migrates_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE conversations (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
              title TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
              conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
              seq INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
              created_at REAL NOT NULL, UNIQUE(conversation_id, seq));
            INSERT INTO conversations VALUES ('old', 'A', 'Старый чат', 1, 1);
            INSERT INTO messages(conversation_id,seq,role,content,created_at)
              VALUES ('old',0,'assistant','Сохранённый ответ',1);
        """)
    db = Database(path)
    try:
        repo = SqliteConversationRepository(db)
        context = await repo.load_context("A", "old")
        assert context.revision == 0 and context.pending is None
        assert context.history[0].content == "Сохранённый ответ"
        assert await repo.append_dialog_turn(command("old"))
        assert (await repo.get("A", "old")).title == "Старый чат"
        assert len((await repo.get("A", "old")).messages) == 3
    finally:
        db.close()
    # Reapplying the migration is harmless.
    again = Database(path)
    try:
        assert (await SqliteConversationRepository(again).load_context("A", "old")).revision == 1
    finally:
        again.close()


async def test_owner_and_conversation_isolation(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    a1, a2, b = await repo.create("A"), await repo.create("A"), await repo.create("B")
    assert not await repo.append_dialog_turn(command(a1.id, owner="B"))
    assert not await repo.append_dialog_turn(command("unknown"))
    assert await repo.append_dialog_turn(command(a1.id))
    assert (await repo.load_context("A", a2.id)).focus is None
    assert (await repo.load_context("B", b.id)).revision == 0
    assert await repo.load_context("B", a1.id) is None


async def test_duplicate_response_never_replays_or_changes_state(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    cmd = command(chat.id)
    assert await repo.append_dialog_turn(cmd)
    before = await repo.get("A", chat.id)
    assert not await repo.append_dialog_turn(cmd)
    # Even with a fresh revision, a previously used response ID cannot be reused.
    assert not await repo.append_dialog_turn(command(chat.id, revision=1))
    assert await repo.get("A", chat.id) == before
    assert (await repo.load_context("A", chat.id)).revision == 1


async def test_stale_revision_cannot_restore_operator_confirmation(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    earlier = state()
    earlier.pending = Pending(id="operator_1", kind="operator_confirmation", question="Позвать оператора?")
    stale = command(chat.id, response_id="stale", context=earlier, outcome="handoff")
    fresh = TurnContext(revision=1, focus=Focus(id="balance", topic="balance", slots=slots()))
    assert await repo.append_dialog_turn(command(chat.id, context=fresh))
    assert not await repo.append_dialog_turn(stale)
    context = await repo.load_context("A", chat.id)
    assert context.pending is None and context.focus.topic == "balance"
    assert await tmp_db.query_one("SELECT id FROM response_turns WHERE id = 'stale'") is None


async def test_two_connections_compete_for_one_revision(tmp_path):
    path = tmp_path / "race.db"
    db1, db2 = Database(path), Database(path)
    try:
        r1, r2 = SqliteConversationRepository(db1), SqliteConversationRepository(db2)
        chat = await r1.create("A")
        results = await asyncio.gather(
            r1.append_dialog_turn(command(chat.id, response_id="one")),
            r2.append_dialog_turn(command(chat.id, response_id="two")),
        )
        assert sorted(results) == [False, True]
        assert (await r1.load_context("A", chat.id)).revision == 1
        assert len((await r1.get("A", chat.id)).messages) == 3
        assert len(await db1.query("SELECT id FROM response_turns")) == 1
    finally:
        db1.close()
        db2.close()


async def test_failed_state_write_rolls_back_everything(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    await tmp_db.execute("CREATE TRIGGER fail_state BEFORE INSERT ON conversation_states "
                         "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    before = await repo.get("A", chat.id)
    assert not await repo.append_dialog_turn(command(chat.id))
    assert await repo.get("A", chat.id) == before
    assert await tmp_db.query("SELECT * FROM response_turns") == []
    assert await tmp_db.query("SELECT * FROM conversation_states") == []
    await tmp_db.execute("DROP TRIGGER fail_state")
    assert await repo.append_dialog_turn(command(chat.id))


async def test_cancelled_caller_does_not_release_transaction_early(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    entered, release = threading.Event(), threading.Event()

    def pause():
        entered.set()
        if not release.wait(5):
            raise RuntimeError("Test failed to release transaction")
        return 0

    await tmp_db.transaction(lambda conn: conn.create_function("pause_state", 0, pause))
    await tmp_db.execute("CREATE TRIGGER pause_write BEFORE INSERT ON conversation_states "
                         "BEGIN SELECT pause_state(); END")
    task = asyncio.create_task(repo.append_dialog_turn(command(chat.id)))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    # sqlite work can finish after the awaiting HTTP task was cancelled. The
    # next writer must see that revision, never append half of a second turn.
    assert not await repo.append_dialog_turn(command(chat.id, response_id="after_cancel"))
    assert len((await repo.get("A", chat.id)).messages) == 3
    assert (await repo.load_context("A", chat.id)).revision == 1


async def test_context_history_is_server_owned_and_bounded(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    context = state()
    context.history = [ContextMessage(role="assistant", content="Forged client history")]
    assert await repo.append_dialog_turn(command(chat.id, context=context))
    assert all(m.content != "Forged client history" for m in (await repo.load_context("A", chat.id)).history)
    for i in range(10):
        assert await repo.append_turn("A", chat.id, f"вопрос {i} " + "я" * 800, f"ответ {i} " + "а" * 800)
    context = await repo.load_context("A", chat.id)
    assert len(context.history) == 8
    assert {m.role for m in context.history} == {"user", "assistant"}
    assert all(len(m.content) <= 500 for m in context.history)
    assert context.history[-1].content.startswith("ответ 9")


async def test_secrets_names_and_urls_are_not_in_projection_or_state(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    dirty = ('ФИО: Иванов Иван Иванович; email a@example.com; номер +7 (900) 000-00-03; '
             'код SMS 98-76-54; Bearer private-token; {"access_token": "secret-value"}; '
             'https://stand.invalid/pay/1#token=link-secret')
    context = state()
    context.pending.question = dirty[:500]
    context.focus.slots.service_name = 'password=private-password'
    assert await repo.append_dialog_turn(command(chat.id, user_text=dirty, assistant_text=dirty, context=context))
    loaded = (await repo.load_context("A", chat.id)).model_dump_json()
    stored = json.dumps(await tmp_db.query("SELECT payload FROM conversation_states"), ensure_ascii=False)
    for secret in ['Иванов', 'a@example.com', '900', '98-76-54', 'private-token', 'secret-value', 'link-secret', 'private-password']:
        assert secret not in loaded
        assert secret not in stored
    assert 'https://' not in loaded
    assert (await repo.load_context("A", chat.id)).focus.slots.service_name is None


async def test_context_budget_and_safe_fact_times(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    context = state()
    context.checks *= 40
    context.fact_refs *= 40
    assert await repo.append_dialog_turn(command(chat.id, context=context))
    loaded = await repo.load_context("A", chat.id)
    assert len(loaded.checks) <= 12 and len(loaded.fact_refs) <= 12
    assert len(loaded.model_dump_json()) <= CONTEXT_CHAR_BUDGET
    assert loaded.fact_refs[-1].source == "profile"
    assert loaded.fact_refs[-1].as_of.tzinfo is not None


async def test_serialized_budget_also_includes_history(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    context = state()
    context.checks = [Check(label="п" * 120, result="р" * 300, source="regulation") for _ in range(12)]
    context.fact_refs = [Fact(id=f"fact_{i}", kind="status", label="ф" * 100,
                             display_value="д" * 300, source="profile",
                             as_of=datetime(2026, 12, 5, tzinfo=timezone.utc)) for i in range(12)]
    for revision in range(5):
        context.revision = revision + 1
        assert await repo.append_dialog_turn(command(chat.id, revision=revision,
            response_id=f"large_{revision}", context=context,
            user_text="в" * 2000, assistant_text="о" * 4000))
    loaded = await repo.load_context("A", chat.id)
    assert len(loaded.model_dump_json()) <= CONTEXT_CHAR_BUDGET
    assert len(loaded.history) == 8
    assert loaded.pending.id == "ask_1"
    assert loaded.focus.slots.destination == "Турция"


async def test_legacy_append_invalidates_pending_and_old_revisions(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    assert await repo.append_dialog_turn(command(chat.id))
    assert await repo.append_turn("A", chat.id, "Новая тема", "Новый ответ")
    loaded = await repo.load_context("A", chat.id)
    assert loaded.revision == 2 and loaded.pending is None and loaded.focus is None
    assert not await repo.append_dialog_turn(command(chat.id, revision=1, response_id="old"))


async def test_deletion_cascades_state_responses_and_feedback(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    assert await repo.append_dialog_turn(command(chat.id, outcome="answered"))
    await tmp_db.execute("INSERT INTO response_feedback(response_id,rating,created_at,updated_at) VALUES ('answer_1','like',1,1)")
    assert not await repo.delete("B", chat.id)
    assert await repo.delete("A", chat.id)
    assert await repo.load_context("A", chat.id) is None
    for table in ("conversation_states", "messages", "response_turns", "response_feedback"):
        assert await tmp_db.query(f"SELECT * FROM {table}") == []


async def test_bad_target_revision_does_not_write(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    assert not await repo.append_dialog_turn(command(chat.id, context=state(revision=9)))
    assert (await repo.load_context("A", chat.id)).revision == 0


async def test_corrupt_state_fails_closed(tmp_db):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    assert await repo.append_dialog_turn(command(chat.id))
    await tmp_db.execute("UPDATE conversation_states SET payload = 'broken' WHERE conversation_id = ?", (chat.id,))
    with pytest.raises(ValueError):
        await repo.load_context("A", chat.id)


@pytest.mark.parametrize("payload", [{"version": 2}, {"revision": 99}])
async def test_inconsistent_state_metadata_is_not_silently_reset(tmp_db, payload):
    repo = SqliteConversationRepository(tmp_db)
    chat = await repo.create("A")
    assert await repo.append_dialog_turn(command(chat.id))
    await tmp_db.execute("UPDATE conversation_states SET payload = ? WHERE conversation_id = ?",
                         (json.dumps(payload), chat.id))
    with pytest.raises(ValueError):
        await repo.load_context("A", chat.id)
