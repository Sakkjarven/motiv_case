"""Хранилище диалогов в SQLite с проверкой владельца (SS-2).

Роутер:
  GET  /conversations           — список текущего владельца, свежие первыми
  POST /conversations           — новый чат с одной канонической репликой приветствия
  GET  /conversations/{id}      — диалог; чужой и неизвестный ID дают одинаковый 404

Порт ConversationRepository используется ядром (backend-chat). Все методы с ID
сверяют владельца. Сохраняются только разрешённые данные: токены, SMS-коды и
ссылки с токенами вычищаются; роли назначает сервер.
"""
from __future__ import annotations

import secrets
import json
import re
import sqlite3
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from .contracts import ConversationDetail, ConversationMessage, ConversationSummary
    from .conversation_titles import DEFAULT_TITLE, TITLE_LIMIT, assign_title
    from .db import Database
    from .dialog_contracts import ContextMessage, SaveTurn, TurnContext
    from .redaction import sanitize_context_text, sanitize_replika
    from .session_routes import check_csrf, require_session
else:
    from contracts import ConversationDetail, ConversationMessage, ConversationSummary
    from conversation_titles import DEFAULT_TITLE, TITLE_LIMIT, assign_title
    from db import Database
    from dialog_contracts import ContextMessage, SaveTurn, TurnContext
    from redaction import sanitize_context_text, sanitize_replika
    from session_routes import check_csrf, require_session

GREETING = "Здравствуйте! Что случилось?"
TOPIC_TITLES = {
    "internet": "Интернет",
    "calls": "Звонки",
    "charges": "Списания",
    "other": "Другое",
}
ALLOWED_ROLES = {"user", "assistant"}
CONTEXT_HISTORY_LIMIT = 8
CONTEXT_COLLECTION_LIMIT = 12
CONTEXT_CHAR_BUDGET = 12_000


def _safe_ref(value: str | None) -> str | None:
    if value is None:
        return None
    # A paid-operation reference carries a server-generated hash, not a phone.
    if re.fullmatch(r"charge\.[0-9a-f]{24}", value):
        return value
    clean = sanitize_context_text(value, 64)
    return value if clean == value and "[скрыто]" not in clean else None


def _bounded_context(context: TurnContext, *, revision: int) -> TurnContext:
    """Project the shared schema; never store caller-supplied history.

    IDs retain their meaning or their whole object is omitted. Redacted place
    and service mentions become unknown, rather than a fabricated slot value.
    """
    data = context.model_dump(mode="json", exclude={"history"})
    data["revision"] = revision
    focus = data["focus"]
    if focus:
        if _safe_ref(focus["id"]) is None:
            data["focus"] = None
        else:
            for key in ("destination", "service_name"):
                value = focus["slots"][key]
                if value:
                    cleaned = sanitize_context_text(value, 80)
                    focus["slots"][key] = cleaned if cleaned and "[скрыто]" not in cleaned else None
    pending = data["pending"]
    if pending:
        question = sanitize_context_text(pending["question"], 500)
        if _safe_ref(pending["id"]) is None or not question:
            data["pending"] = None
        else:
            pending["question"] = question
    checks = []
    for item in data["checks"][-CONTEXT_COLLECTION_LIMIT:]:
        item["label"] = sanitize_context_text(item["label"], 120)
        item["result"] = sanitize_context_text(item["result"], 300)
        if item["label"] and item["result"]:
            checks.append(item)
    data["checks"] = checks
    facts = []
    for item in data["fact_refs"][-CONTEXT_COLLECTION_LIMIT:]:
        if _safe_ref(item["id"]) is None:
            continue
        subject = item["subject_ref"]
        if subject is not None and _safe_ref(subject) is None:
            continue
        item["label"] = sanitize_context_text(item["label"], 100)
        item["display_value"] = sanitize_context_text(item["display_value"], 300)
        if item["label"] and item["display_value"] and not any(
            "[скрыто]" in item[key] for key in ("label", "display_value")
        ):
            facts.append(item)
    data["fact_refs"] = facts
    return _fit_context(TurnContext.model_validate(data))


def _fit_context(context: TurnContext) -> TurnContext:
    # Count serialized characters including keys, so the complete projection
    # has a predictable ceiling. Preserve pending/focus and the newest history.
    while len(context.model_dump_json()) > CONTEXT_CHAR_BUDGET:
        if context.fact_refs:
            context.fact_refs.pop(0)
        elif context.checks:
            context.checks.pop(0)
        elif context.history:
            context.history.pop(0)
        else:
            raise ValueError("Context exceeds storage budget")
    return context


def _invalidate_legacy_state(conn, conversation_id: str, now: float) -> None:
    """A legacy append cannot safely preserve a structured pending action."""
    conn.execute(
        "INSERT INTO conversation_states (conversation_id, version, revision, payload, updated_at)"
        " VALUES (?, 1, 1, '{}', ?) ON CONFLICT(conversation_id) DO UPDATE SET"
        " revision = conversation_states.revision + 1, payload = '{}', updated_at = excluded.updated_at",
        (conversation_id, now),
    )

def _isoformat(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


class SqliteConversationRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def load_context(self, owner_id: str, conversation_id: str) -> TurnContext | None:
        """Owned, consistent snapshot; legacy chats start with empty state.

        Never accepts client history. Unknown/corrupt state versions fail closed
        instead of resetting revision and enabling an old pending action.
        """
        def load(conn):
            owned = conn.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            ).fetchone()
            if owned is None:
                return None
            state = conn.execute(
                "SELECT version, revision, payload FROM conversation_states WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if state is None:
                context = TurnContext()
            else:
                if state["version"] != 1:
                    raise ValueError("Unsupported stored context version")
                payload = json.loads(state["payload"])
                if not isinstance(payload, dict):
                    raise ValueError("Invalid stored context")
                if payload.get("version", state["version"]) != state["version"]:
                    raise ValueError("Inconsistent stored context version")
                if payload.get("revision", state["revision"]) != state["revision"]:
                    raise ValueError("Inconsistent stored context revision")
                payload.update(version=state["version"], revision=state["revision"], history=[])
                context = _bounded_context(TurnContext.model_validate(payload), revision=state["revision"])
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE conversation_id = ?"
                " AND role IN ('user', 'assistant') ORDER BY seq DESC LIMIT ?",
                (conversation_id, CONTEXT_HISTORY_LIMIT),
            ).fetchall()
            for row in reversed(rows):
                text = sanitize_context_text(row["content"], 500)
                if text:
                    context.history.append(ContextMessage(role=row["role"], content=text))
            return _fit_context(context)

        return await self.db.transaction(load)

    async def append_dialog_turn(self, command: SaveTurn) -> bool:
        """CAS commit of messages, state and response ID, or no writes.

        True authorizes the caller to publish the buffered content events.
        False covers foreign/missing chats, stale revision and duplicate IDs;
        the caller must emit only a safe error, never buttons or handoff.
        Repeating the same response ID is rejected, not replayed.
        """
        if command.context.revision != command.revision + 1:
            return False
        user_text = sanitize_replika(command.user_text)
        assistant_text = sanitize_replika(command.assistant_text)
        if not user_text or not assistant_text:
            return False
        context = _bounded_context(command.context, revision=command.revision + 1)
        payload = context.model_dump_json(exclude={"history"})

        def commit(conn):
            owned = conn.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND owner_id = ?",
                (command.conversation_id, command.owner_id),
            ).fetchone()
            if owned is None:
                return False
            row = conn.execute(
                "SELECT revision FROM conversation_states WHERE conversation_id = ?",
                (command.conversation_id,),
            ).fetchone()
            if (row["revision"] if row else 0) != command.revision:
                return False
            if conn.execute("SELECT 1 FROM response_turns WHERE id = ?", (command.response_id,)).fetchone():
                return False
            now = time.time()
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE conversation_id = ?",
                (command.conversation_id,),
            ).fetchone()[0]
            conn.executemany(
                "INSERT INTO messages (conversation_id, seq, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                [(command.conversation_id, seq, "user", user_text, now),
                 (command.conversation_id, seq + 1, "assistant", assistant_text, now)],
            )
            conn.execute(
                "INSERT INTO response_turns (id, conversation_id, message_seq, outcome, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (command.response_id, command.conversation_id, seq + 1, command.outcome, now),
            )
            conn.execute(
                "INSERT INTO conversation_states (conversation_id, version, revision, payload, updated_at)"
                " VALUES (?, 1, ?, ?, ?) ON CONFLICT(conversation_id) DO UPDATE SET"
                " version = excluded.version, revision = excluded.revision, payload = excluded.payload,"
                " updated_at = excluded.updated_at",
                (command.conversation_id, context.revision, payload, now),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, command.conversation_id))
            assign_title(conn, command.owner_id, command.conversation_id)
            return True

        try:
            return await self.db.transaction(commit)
        except sqlite3.IntegrityError:
            # A constraint failure is a rolled-back save, not a successful turn.
            return False

    async def create(self, owner_id: str, title: str | None = None) -> ConversationDetail:
        conversation_id = secrets.token_hex(8)
        title = sanitize_replika(title or "")
        now = time.time()

        def create_with_greeting(conn):
            conn.execute(
                "INSERT INTO conversations (id, owner_id, title, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (conversation_id, owner_id, title, now, now),
            )
            conn.execute(
                "INSERT INTO messages (conversation_id, seq, role, content, created_at)"
                " VALUES (?, 0, 'assistant', ?, ?)",
                (conversation_id, GREETING, now),
            )

        await self.db.transaction(create_with_greeting)
        return ConversationDetail(
            id=conversation_id,
            title=title or DEFAULT_TITLE,
            updated_at=_isoformat(now),
            messages=[ConversationMessage(role="assistant", content=GREETING)],
        )

    async def list(self, owner_id: str) -> list[ConversationSummary]:
        rows = await self.db.query(
            "SELECT id, title, updated_at FROM conversations WHERE owner_id = ?"
            " ORDER BY updated_at DESC, id DESC",
            (owner_id,),
        )
        return [
            ConversationSummary(
                id=r["id"],
                title=r["title"] or DEFAULT_TITLE,
                updated_at=_isoformat(r["updated_at"]),
            )
            for r in rows
        ]

    async def get(self, owner_id: str, conversation_id: str) -> ConversationDetail | None:
        row = await self.db.query_one(
            "SELECT id, title, updated_at FROM conversations WHERE id = ? AND owner_id = ?",
            (conversation_id, owner_id),
        )
        if row is None:
            return None
        msgs = await self.db.query(
            "SELECT m.role, m.content, t.id AS response_id, t.outcome, f.rating, f.reason, f.comment"
            " FROM messages m LEFT JOIN response_turns t ON t.conversation_id = m.conversation_id"
            " AND t.message_seq = m.seq LEFT JOIN response_feedback f ON f.response_id = t.id"
            " WHERE m.conversation_id = ? ORDER BY m.seq",
            (conversation_id,),
        )
        return ConversationDetail(
            id=row["id"],
            title=row["title"] or DEFAULT_TITLE,
            updated_at=_isoformat(row["updated_at"]),
            messages=[ConversationMessage(
                role=m["role"], content=m["content"], response_id=m["response_id"],
                feedback_eligible=m["outcome"] == "answered",
                feedback={"rating": m["rating"], "reason": m["reason"], "comment": m["comment"]}
                if m["rating"] else None,
            ) for m in msgs],
        )

    async def append(
        self, owner_id: str, conversation_id: str, role: str, content: str
    ) -> bool:
        """Добавляет реплику. False — диалог не принадлежит владельцу или роль недопустима."""
        if role not in ALLOWED_ROLES:
            return False
        return await self._append_messages(owner_id, conversation_id, ((role, content),))

    async def append_turn(self, owner_id: str, conversation_id: str, user_text: str, assistant_text: str,
                          *, response_id: str | None = None, outcome: str = "answered") -> bool:
        """Сохраняет обе реплики хода в одном порядке или не сохраняет ни одной."""
        return await self._append_messages(
            owner_id, conversation_id, (("user", user_text), ("assistant", assistant_text)),
            response_id=response_id, outcome=outcome,
        )

    async def _append_messages(self, owner_id: str, conversation_id: str, messages: tuple[tuple[str, str], ...],
                               *, response_id: str | None = None, outcome: str = "answered") -> bool:
        clean = [(role, sanitize_replika(content or "")) for role, content in messages]
        if any(not content for _, content in clean):
            return False

        def write(conn):
            now = time.time()
            changed = conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ? AND owner_id = ?",
                (now, conversation_id, owner_id),
            ).rowcount
            if not changed:
                return False
            next_seq = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()[0]
            conn.executemany(
                "INSERT INTO messages (conversation_id, seq, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                [(conversation_id, next_seq + offset, role, content, now) for offset, (role, content) in enumerate(clean)],
            )
            if response_id is not None:
                conn.execute(
                    "INSERT INTO response_turns (id, conversation_id, message_seq, outcome, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (response_id, conversation_id, next_seq + len(clean) - 1, outcome, now),
                )
            _invalidate_legacy_state(conn, conversation_id, now)
            assign_title(conn, owner_id, conversation_id)
            return True

        return await self.db.transaction(write)

    async def rename(self, owner_id: str, conversation_id: str, title: str) -> ConversationSummary | None:
        title = sanitize_replika(title) or DEFAULT_TITLE

        def update(conn):
            return conn.execute(
                "UPDATE conversations SET title = ? WHERE id = ? AND owner_id = ? RETURNING updated_at",
                (title, conversation_id, owner_id),
            ).fetchone()

        row = await self.db.transaction(update)
        if row is None:
            return None
        return ConversationSummary(id=conversation_id, title=title, updated_at=_isoformat(row["updated_at"]))

    async def delete(self, owner_id: str, conversation_id: str) -> bool:
        def remove(conn):
            return conn.execute(
                "DELETE FROM conversations WHERE id = ? AND owner_id = ?", (conversation_id, owner_id),
            ).rowcount == 1

        return await self.db.transaction(remove)


# ---------------------------------------------------------------------------
# Роутер FastAPI
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/conversations", tags=["conversations"])


class RenameIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=TITLE_LIMIT)


def _repo(request: Request) -> SqliteConversationRepository:
    return request.app.state.conversations


@router.get("")
async def list_conversations(request: Request):
    owner_id = (await require_session(request)).owner_id
    items = await _repo(request).list(owner_id)
    return {"conversations": [i.model_dump() for i in items]}


@router.post("")
async def create_conversation(request: Request, body: dict | None = None):
    check_csrf(request)
    owner_id = (await require_session(request)).owner_id
    topic = (body or {}).get("topic") if isinstance(body, dict) else None
    title = TOPIC_TITLES.get(topic) if isinstance(topic, str) else None
    detail = await _repo(request).create(owner_id, title=title)
    return detail.model_dump()


@router.get("/{conversation_id}")
async def get_conversation(conversation_id: str, request: Request):
    owner_id = (await require_session(request)).owner_id
    detail = await _repo(request).get(owner_id, conversation_id)
    if detail is None:
        # Чужой и неизвестный ID неразличимы для клиента.
        raise HTTPException(status_code=404, detail="Диалог не найден")
    return detail.model_dump()


@router.patch("/{conversation_id}")
async def rename_conversation(conversation_id: str, body: RenameIn, request: Request):
    check_csrf(request)
    owner_id = (await require_session(request)).owner_id
    summary = await _repo(request).rename(owner_id, conversation_id, body.title)
    if summary is None:
        raise HTTPException(status_code=404, detail="Диалог не найден")
    return summary.model_dump()


@router.delete("/{conversation_id}")
async def delete_conversation(conversation_id: str, request: Request):
    check_csrf(request)
    owner_id = (await require_session(request)).owner_id
    if not await _repo(request).delete(owner_id, conversation_id):
        raise HTTPException(status_code=404, detail="Диалог не найден")
    return {"ok": True}
