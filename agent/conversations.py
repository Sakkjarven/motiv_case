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
    from .db import Database
    from .dialog_contracts import ContextMessage, SaveTurn, TurnContext
    from .redaction import sanitize_context_text, sanitize_replika
    from .session_routes import check_csrf, require_session
else:
    from contracts import ConversationDetail, ConversationMessage, ConversationSummary
    from db import Database
    from dialog_contracts import ContextMessage, SaveTurn, TurnContext
    from redaction import sanitize_context_text, sanitize_replika
    from session_routes import check_csrf, require_session

GREETING = "Здравствуйте! Что случилось?"
DEFAULT_TITLE = "Новый чат"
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

    async def append_dialog_turn(self, command: SaveTurn, *, session_id: str | None = None,
                                 request_id: str | None = None, blocks: list | None = None,
                                 offer: dict | None = None, title_text: str | None = None) -> bool:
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
            if session_id is not None and not self._session_current(conn, session_id, command.owner_id):
                return False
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
                "INSERT INTO response_display VALUES (?, ?, ?, ?)",
                (command.response_id, command.conversation_id, request_id,
                 json.dumps(blocks or [], ensure_ascii=False)),
            )
            if offer is not None:
                conn.execute(
                    "INSERT INTO handoff_actions (id, response_id, conversation_id, session_id, revision, payload)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (offer["id"], command.response_id, command.conversation_id, session_id,
                     context.revision, json.dumps(offer["payload"], ensure_ascii=False)),
                )
            conn.execute(
                "INSERT INTO conversation_states (conversation_id, version, revision, payload, updated_at)"
                " VALUES (?, 1, ?, ?, ?) ON CONFLICT(conversation_id) DO UPDATE SET"
                " version = excluded.version, revision = excluded.revision, payload = excluded.payload,"
                " updated_at = excluded.updated_at",
                (command.conversation_id, context.revision, payload, now),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, command.conversation_id))
            self._auto_title(conn, command.conversation_id, title_text)
            return True

        try:
            return await self.db.transaction(commit)
        except sqlite3.IntegrityError:
            # A constraint failure is a rolled-back save, not a successful turn.
            return False

    async def create(self, owner_id: str, title: str | None = None) -> ConversationDetail:
        conversation_id = secrets.token_hex(8)
        mode = "pending" if title is None else "fixed"
        title = sanitize_replika(title or "") or DEFAULT_TITLE
        now = time.time()

        def create_with_greeting(conn):
            conn.execute(
                "INSERT INTO conversations (id, owner_id, title, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (conversation_id, owner_id, title, now, now),
            )
            conn.execute("INSERT INTO conversation_names VALUES (?, ?)", (conversation_id, mode))
            conn.execute(
                "INSERT INTO messages (conversation_id, seq, role, content, created_at)"
                " VALUES (?, 0, 'assistant', ?, ?)",
                (conversation_id, GREETING, now),
            )

        await self.db.transaction(create_with_greeting)
        return ConversationDetail(
            id=conversation_id,
            title=title,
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
                title=r["title"],
                updated_at=_isoformat(r["updated_at"]),
            )
            for r in rows
        ]

    async def get(self, owner_id: str, conversation_id: str, *, session_id: str | None = None) -> ConversationDetail | None:
        row = await self.db.query_one(
            "SELECT id, title, updated_at FROM conversations WHERE id = ? AND owner_id = ?",
            (conversation_id, owner_id),
        )
        if row is None:
            return None
        msgs = await self.db.query(
            "SELECT m.role, m.content, t.id AS response_id, t.outcome, f.rating, f.reason, f.comment,"
            " d.request_id, d.blocks, a.status AS action_status, a.ticket_id,"
            " CASE WHEN a.status = 'offered' AND a.revision = s.revision AND a.session_id = ?"
            " THEN a.id END AS active_action_id,"
            " CASE WHEN a.status = 'offered' AND a.revision = s.revision AND a.session_id = ?"
            " THEN a.payload END AS active_payload"
            " FROM messages m LEFT JOIN response_turns t ON t.conversation_id = m.conversation_id"
            " AND t.message_seq = m.seq LEFT JOIN response_feedback f ON f.response_id = t.id"
            " LEFT JOIN response_display d ON d.response_id = t.id"
            " LEFT JOIN handoff_actions a ON a.response_id = t.id"
            " LEFT JOIN conversation_states s ON s.conversation_id = m.conversation_id"
            " WHERE m.conversation_id = ? ORDER BY m.seq",
            (session_id, session_id, conversation_id),
        )
        return ConversationDetail(
            id=row["id"],
            title=row["title"],
            updated_at=_isoformat(row["updated_at"]),
            messages=[ConversationMessage(
                role=m["role"], content=m["content"], response_id=m["response_id"],
                feedback_eligible=m["outcome"] == "answered",
                feedback={"rating": m["rating"], "reason": m["reason"], "comment": m["comment"]}
                if m["rating"] else None,
                request_id=m["request_id"], blocks=json.loads(m["blocks"]) if m["blocks"] else None,
                operation={
                    "kind": "handoff",
                    "status": "expired" if m["action_status"] == "offered" and not m["active_action_id"]
                    else m["action_status"],
                    "ticket_id": m["ticket_id"],
                    **({"action_id": m["active_action_id"], **json.loads(m["active_payload"])}
                       if m["active_action_id"] else {}),
                }
                if m["action_status"] else None,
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
            if len(clean) == 2:
                self._auto_title(conn, conversation_id, clean[0][1])
            return True

        return await self.db.transaction(write)

    async def rename(self, owner_id: str, conversation_id: str, title: str) -> ConversationSummary | None:
        title = sanitize_replika(title) or DEFAULT_TITLE

        def update(conn):
            row = conn.execute(
                "UPDATE conversations SET title = ? WHERE id = ? AND owner_id = ? RETURNING updated_at",
                (title, conversation_id, owner_id),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE conversation_names SET mode = 'fixed' WHERE conversation_id = ?",
                             (conversation_id,))
            return row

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

    @staticmethod
    def _auto_title(conn, conversation_id: str, text: str | None) -> None:
        title = " ".join(sanitize_context_text(text or "", 2000).split())[:70].rstrip()
        if title and conn.execute(
            "UPDATE conversation_names SET mode = 'fixed' WHERE conversation_id = ? AND mode = 'pending'",
            (conversation_id,),
        ).rowcount:
            conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))

    @staticmethod
    def _session_current(conn, session_id: str, owner_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sessions WHERE id = ? AND owner_id = ? AND access_expires_at > ?",
            (session_id, owner_id, time.time()),
        ).fetchone() is not None

    async def claim_handoff(self, owner_id: str, session_id: str, conversation_id: str, action_id: str):
        def claim(conn):
            row = conn.execute(
                "SELECT a.*, s.revision AS current_revision FROM handoff_actions a"
                " JOIN conversations c ON c.id = a.conversation_id"
                " JOIN conversation_states s ON s.conversation_id = c.id"
                " WHERE a.id = ? AND a.conversation_id = ? AND c.owner_id = ? AND a.session_id = ?",
                (action_id, conversation_id, owner_id, session_id),
            ).fetchone()
            if row is None or not self._session_current(conn, session_id, owner_id):
                return None
            if row["status"] != "offered":
                return {"status": row["status"], "ticket_id": row["ticket_id"]}
            if row["revision"] != row["current_revision"]:
                return {"status": "expired", "ticket_id": None}
            conn.execute("UPDATE handoff_actions SET status = 'sending' WHERE id = ?", (action_id,))
            return {"payload": json.loads(row["payload"])}
        return await self.db.transaction(claim)

    async def finish_handoff(self, action_id: str, status: str, ticket_id: str | None):
        def finish(conn):
            row = conn.execute(
                "UPDATE handoff_actions SET status = ?, ticket_id = ? WHERE id = ? AND status = 'sending'"
                " RETURNING response_id",
                (status, ticket_id, action_id),
            ).fetchone()
            if row:
                outcome = "handoff" if status == "confirmed" else "error"
                conn.execute("UPDATE response_turns SET outcome = ? WHERE id = ?", (outcome, row["response_id"]))

        await self.db.transaction(finish)


# ---------------------------------------------------------------------------
# Роутер FastAPI
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/conversations", tags=["conversations"])


class RenameIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=70)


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
    session = await require_session(request)
    detail = await _repo(request).get(session.owner_id, conversation_id, session_id=session.id)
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
