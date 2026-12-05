"""Серверные сессии абонентов (SS-1).

TeamBasic и refresh-обмены живут только на сервере. Браузер держит access_token
в памяти и получает случайный ID сессии в HttpOnly-cookie. Владелец сессии —
номер, подтверждённый стендом (ответ /profile для токена этой сессии), а не
номер из текста сообщения и не непроверенный JWT.

Одновременно на сессию выполняется максимум один refresh-обмен: в БД хранится
refreshing_until, повторный обмен до его истечения отклоняется (SessionRefreshInProgress).
"""
from __future__ import annotations

import base64
import json
import secrets
import time

if __package__:
    from .contracts import StandError
    from .db import Database
    from .stand_client import StandClient
else:
    from contracts import StandError
    from db import Database
    from stand_client import StandClient


class SessionError(Exception):
    """Ошибка уровня сессий (сопоставляется с HTTP-статусом в роутере)."""

    def __init__(self, status: int, code: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class SessionRefreshInProgress(SessionError):
    def __init__(self) -> None:
        super().__init__(429, None, "Обновление сессии уже выполняется")


class SessionRecord:
    def __init__(self, row: dict) -> None:
        self.id: str = row["id"]
        self.owner_id: str = row["owner_id"]
        self.access_token: str = row["access_token"]
        self.refresh_token: str | None = row["refresh_token"]
        self.access_expires_at: float = row["access_expires_at"]
        self.refreshing_until: float = row["refreshing_until"]
        self.created_at: float = row["created_at"]


def jwt_expires_in(access_token: str) -> int | None:
    """Срок действия JWT без проверки подписи (для bootstrap из WebView)."""
    try:
        payload = access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        exp = data.get("exp")
        if isinstance(exp, (int, float)):
            return max(0, int(exp - time.time()))
    except Exception:  # noqa: BLE001 — токен может быть любым
        return None
    return None


class SessionStore:
    """Хранилище сессий в SQLite."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def create(
        self,
        owner_id: str,
        access_token: str,
        refresh_token: str | None,
        expires_in: int | None,
    ) -> SessionRecord:
        session_id = secrets.token_hex(16)
        now = time.time()
        expires_at = now + (3600 if expires_in is None else max(0, expires_in))
        await self.db.execute(
            "INSERT INTO sessions (id, owner_id, access_token, refresh_token, access_expires_at, refreshing_until, created_at)"
            " VALUES (?, ?, ?, ?, ?, 0, ?)",
            (session_id, owner_id, access_token, refresh_token, expires_at, now),
        )
        row = await self.db.query_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return SessionRecord(row)

    async def get(self, session_id: str) -> SessionRecord | None:
        row = await self.db.query_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return SessionRecord(row) if row else None

    async def update_tokens(
        self, session_id: str, access_token: str, refresh_token: str | None,
        expires_in: int | None, lease: float,
    ) -> bool:
        now = time.time()
        expires_at = now + (3600 if expires_in is None else max(0, expires_in))

        def update(conn):
            return conn.execute(
                "UPDATE sessions SET access_token = ?, refresh_token = ?, access_expires_at = ?, refreshing_until = 0"
                " WHERE id = ? AND refreshing_until = ?",
                (access_token, refresh_token, expires_at, session_id, lease),
            ).rowcount == 1

        return await self.db.transaction(update)

    async def acquire_refresh(self, session_id: str, now: float, until: float) -> bool:
        def acquire(conn):
            return conn.execute(
                "UPDATE sessions SET refreshing_until = ? WHERE id = ? AND refreshing_until <= ?",
                (until, session_id, now),
            ).rowcount == 1

        return await self.db.transaction(acquire)

    async def release_refresh(self, session_id: str, lease: float) -> None:
        await self.db.execute(
            "UPDATE sessions SET refreshing_until = 0 WHERE id = ? AND refreshing_until = ?", (session_id, lease)
        )

    async def delete(self, session_id: str) -> None:
        await self.db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


class SessionService:
    """Сценарии login / bootstrap / refresh / logout."""

    def __init__(self, store: SessionStore, stand: StandClient) -> None:
        self.store = store
        self.stand = stand

    @staticmethod
    async def _owner_from_profile(access_token: str, stand: StandClient) -> str:
        """Владелец — номер из ответа стенда для этого токена (доверенный источник)."""
        try:
            profile = await stand.get_profile(access_token)
        except StandError as exc:
            raise SessionError(401, exc.code, exc.message or "Не удалось подтвердить сессию") from exc
        owner_id = profile.owner_id
        if not owner_id:
            raise SessionError(502, None, "Не удалось подтвердить владельца сессии")
        return owner_id

    async def login(self, username: str, password: str) -> SessionRecord:
        try:
            tokens = await self.stand.token_password(username, password)
        except StandError as exc:
            raise SessionError(401, exc.code, exc.message or "Неверный логин или пароль") from exc
        owner_id = await self._owner_from_profile(tokens.access_token, self.stand)
        return await self.store.create(
            owner_id, tokens.access_token, tokens.refresh_token, tokens.expires_in
        )

    async def bootstrap(self, access_token: str) -> SessionRecord:
        """Токен из WebView: проверяем принадлежность через стенд, затем создаём сессию."""
        owner_id = await self._owner_from_profile(access_token, self.stand)
        expires_in = jwt_expires_in(access_token)
        return await self.store.create(owner_id, access_token, None, expires_in)

    async def refresh(self, session_id: str) -> SessionRecord:
        now = time.time()
        lease = now + 60
        if not await self.store.acquire_refresh(session_id, now, lease):
            if await self.store.get(session_id) is None:
                raise SessionError(401, None, "Сессия не найдена")
            raise SessionRefreshInProgress()
        try:
            session = await self.store.get(session_id)
            if session is None:
                raise SessionError(401, None, "Сессия не найдена")
            if not session.refresh_token:
                raise SessionError(401, 10121, "Сессия истекла, войдите заново")
            try:
                tokens = await self.stand.token_refresh(session.refresh_token)
            except StandError as exc:
                raise SessionError(401, exc.code, exc.message or "Сессия истекла") from exc
            if await self._owner_from_profile(tokens.access_token, self.stand) != session.owner_id:
                await self.store.delete(session_id)
                raise SessionError(401, None, "Войдите в приложение снова")
            applied = await self.store.update_tokens(
                session_id, tokens.access_token, tokens.refresh_token, tokens.expires_in, lease
            )
            if not applied:
                raise SessionError(401, None, "Сессия не найдена")
            return await self.active_session(session_id)
        finally:
            await self.store.release_refresh(session_id, lease)

    async def logout(self, session_id: str) -> None:
        await self.store.delete(session_id)

    async def active_session(self, session_id: str) -> SessionRecord:
        session = await self.store.get(session_id)
        if session is None:
            raise SessionError(401, None, "Сессия не найдена")
        if not session.owner_id or not session.access_token or session.access_expires_at <= time.time():
            raise SessionError(401, 10121, "Сессия истекла, войдите заново")
        return session

    async def owner_id(self, session_id: str) -> str:
        return (await self.active_session(session_id)).owner_id
