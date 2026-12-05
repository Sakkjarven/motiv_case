"""Тонкий SQLite-слой: один файл, WAL, все операции через asyncio.to_thread.

Схема:
  sessions      — серверные сессии (владелец, токены, сроки)
  conversations — диалоги владельцев
  messages      — сохранённые текстовые реплики диалогов
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from collections.abc import Callable
from typing import TypeVar

_Result = TypeVar("_Result")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id                 TEXT PRIMARY KEY,
    owner_id           TEXT NOT NULL,
    access_token       TEXT NOT NULL,
    refresh_token      TEXT,
    access_expires_at  REAL NOT NULL,
    refreshing_until   REAL NOT NULL DEFAULT 0,
    created_at         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    owner_id    TEXT NOT NULL,
    title       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations(owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    created_at      REAL NOT NULL,
    UNIQUE (conversation_id, seq)
);

CREATE TABLE IF NOT EXISTS response_turns (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    message_seq     INTEGER NOT NULL,
    outcome         TEXT NOT NULL,
    created_at      REAL NOT NULL,
    UNIQUE (conversation_id, message_seq)
);
CREATE TABLE IF NOT EXISTS response_feedback (
    response_id TEXT PRIMARY KEY REFERENCES response_turns(id) ON DELETE CASCADE,
    rating      TEXT NOT NULL CHECK (rating IN ('like', 'dislike')),
    reason      TEXT,
    comment     TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

-- Additive migration: existing conversations/messages/feedback are preserved.
-- A missing row means version 1, revision 0, with empty structured state.
CREATE TABLE IF NOT EXISTS conversation_states (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    version         INTEGER NOT NULL CHECK (version = 1),
    revision        INTEGER NOT NULL CHECK (revision >= 1),
    payload         TEXT NOT NULL,
    updated_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_names (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('pending', 'fixed'))
);
CREATE TABLE IF NOT EXISTS response_display (
    response_id TEXT PRIMARY KEY REFERENCES response_turns(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT,
    blocks TEXT NOT NULL,
    UNIQUE (conversation_id, request_id)
);
CREATE TABLE IF NOT EXISTS handoff_actions (
    id TEXT PRIMARY KEY,
    response_id TEXT NOT NULL UNIQUE REFERENCES response_turns(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'offered',
    ticket_id TEXT
);
"""


class Database:
    """Асинхронная обёртка над sqlite3. Все операции — в одном потоке-исполнителе."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = asyncio.Lock()
        self._thread_lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_SCHEMA)
            # Existing titles have no reliable provenance, including "Новый чат".
            conn.execute("INSERT OR IGNORE INTO conversation_names SELECT id, 'fixed' FROM conversations")
            conn.commit()
            self._conn = conn
        return self._conn

    async def execute(self, sql: str, params: tuple = ()) -> int:
        async with self._lock:
            def _run() -> int:
                with self._thread_lock:
                    cur = self._get_conn().execute(sql, params)
                    self._get_conn().commit()
                    return cur.lastrowid or 0
            return await asyncio.to_thread(_run)

    async def transaction(self, operation: Callable[[sqlite3.Connection], _Result]) -> _Result:
        """Run dependent writes together, with rollback if the operation fails."""
        async with self._lock:
            def _run() -> _Result:
                with self._thread_lock:
                    conn = self._get_conn()
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        return operation(conn)
            return await asyncio.to_thread(_run)

    async def query(self, sql: str, params: tuple = ()) -> list[dict]:
        async with self._lock:
            def _run() -> list[dict]:
                with self._thread_lock:
                    rows = self._get_conn().execute(sql, params).fetchall()
                    return [dict(r) for r in rows]
            return await asyncio.to_thread(_run)

    async def query_one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = await self.query(sql, params)
        return rows[0] if rows else None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
