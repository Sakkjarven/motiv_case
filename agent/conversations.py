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
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from .contracts import ConversationDetail, ConversationMessage, ConversationSummary
    from .db import Database
    from .redaction import sanitize_replika
    from .session_routes import check_csrf, require_session
else:
    from contracts import ConversationDetail, ConversationMessage, ConversationSummary
    from db import Database
    from redaction import sanitize_replika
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

def _isoformat(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


class SqliteConversationRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def create(self, owner_id: str, title: str | None = None) -> ConversationDetail:
        conversation_id = secrets.token_hex(8)
        title = sanitize_replika(title or "") or DEFAULT_TITLE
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
            title=row["title"],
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
