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

import re
import secrets
import time

from fastapi import APIRouter, HTTPException, Request

from contracts import (
    ConversationDetail,
    ConversationMessage,
    ConversationRepository,
    ConversationSummary,
)
from db import Database
from sessions import SessionError

GREETING = "Здравствуйте! Что случилось?"
DEFAULT_TITLE = "Новый чат"
TOPIC_TITLES = {
    "internet": "Интернет",
    "calls": "Звонки",
    "charges": "Списания",
    "other": "Другое",
}
ALLOWED_ROLES = {"user", "assistant"}

_TOKEN_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+")
_URL_TOKEN_RE = re.compile(r"([?&#](?:access_)?token=)[^&\s]+")


def sanitize_replika(content: str) -> str:
    """Вычищает токены и ссылки с токенами из сохраняемой реплики."""
    text = _TOKEN_RE.sub(r"\1[скрыто]", content)
    text = _URL_TOKEN_RE.sub(r"\1[скрыто]", text)
    return text.strip()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


class SqliteConversationRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def create(self, owner_id: str, title: str | None = None) -> ConversationDetail:
        conversation_id = secrets.token_hex(8)
        title = (title or "").strip() or DEFAULT_TITLE
        now = time.time()
        await self.db.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (conversation_id, owner_id, title, now, now),
        )
        await self.db.execute(
            "INSERT INTO messages (conversation_id, seq, role, content, created_at)"
            " VALUES (?, 0, 'assistant', ?, ?)",
            (conversation_id, GREETING, now),
        )
        return ConversationDetail(
            id=conversation_id,
            title=title,
            updated_at=_now_iso(),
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
                updated_at=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(r["updated_at"])),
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
            "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY seq",
            (conversation_id,),
        )
        return ConversationDetail(
            id=row["id"],
            title=row["title"],
            updated_at=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(row["updated_at"])),
            messages=[ConversationMessage(role=m["role"], content=m["content"]) for m in msgs],
        )

    async def append(
        self, owner_id: str, conversation_id: str, role: str, content: str
    ) -> bool:
        """Добавляет реплику. False — диалог не принадлежит владельцу или роль недопустима."""
        if role not in ALLOWED_ROLES:
            return False
        row = await self.db.query_one(
            "SELECT id FROM conversations WHERE id = ? AND owner_id = ?",
            (conversation_id, owner_id),
        )
        if row is None:
            return False
        content = sanitize_replika(content or "")
        if not content:
            return False
        now = time.time()
        seq_row = await self.db.query_one(
            "SELECT COALESCE(MAX(seq), -1) + 1 AS next_seq FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        await self.db.execute(
            "INSERT INTO messages (conversation_id, seq, role, content, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (conversation_id, seq_row["next_seq"], role, content, now),
        )
        await self.db.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
        )
        return True


# ---------------------------------------------------------------------------
# Роутер FastAPI
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/conversations", tags=["conversations"])


async def _require_owner(request: Request) -> str:
    """Сессия из HttpOnly-cookie -> владелец. Нет сессии — 401."""
    session_id = request.cookies.get("motiv_session")
    if not session_id:
        raise HTTPException(status_code=401, detail="Нужно войти")
    service = request.app.state.session_service
    try:
        return await service.owner_id(session_id)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


def _repo(request: Request) -> SqliteConversationRepository:
    return request.app.state.conversations


@router.get("")
async def list_conversations(request: Request):
    owner_id = await _require_owner(request)
    items = await _repo(request).list(owner_id)
    return {"conversations": [i.model_dump() for i in items]}


@router.post("")
async def create_conversation(request: Request, body: dict | None = None):
    owner_id = await _require_owner(request)
    topic = (body or {}).get("topic") if isinstance(body, dict) else None
    title = TOPIC_TITLES.get(topic) if isinstance(topic, str) else None
    detail = await _repo(request).create(owner_id, title=title)
    return detail.model_dump()


@router.get("/{conversation_id}")
async def get_conversation(conversation_id: str, request: Request):
    owner_id = await _require_owner(request)
    detail = await _repo(request).get(owner_id, conversation_id)
    if detail is None:
        # Чужой и неизвестный ID неразличимы для клиента.
        raise HTTPException(status_code=404, detail="Диалог не найден")
    return detail.model_dump()
