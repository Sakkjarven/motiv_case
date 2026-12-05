"""Адаптер стенда: OAuth-обмен, типизированное чтение /profile и /kb/search.

Все вызовы идут с Basic-доступом сайта (общий для команд) и Bearer абонента,
где требуется. Ошибки стенда, таймауты и кривые поля преобразуются в
предсказуемые типизированные результаты (см. contracts.StandError).
"""
from __future__ import annotations

import base64

import httpx
import pydantic

if __package__:
    from .contracts import KBArticle, ProfileSnapshot, StandError, StandTimeout, StandTokens, StandUnavailable
else:
    from contracts import KBArticle, ProfileSnapshot, StandError, StandTimeout, StandTokens, StandUnavailable

DEFAULT_TIMEOUT = 15.0


class StandClient:
    """Клиент учебного стенда Мотива."""

    def __init__(
        self,
        base_url: str,
        site_auth: str | None = None,
        client_id: str = "",
        client_secret: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        verify: bool | str = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        # Basic-доступ сайта стенда (общий для всех команд, выдаётся организаторами).
        self.site_auth = site_auth or ""
        self._client_id = client_id
        self._client_secret = client_secret
        self._timeout = timeout
        self._verify = verify
        self._transport = transport

    # -- внутренние помощники -------------------------------------------------

    def _headers(self, bearer: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.site_auth:
            headers["Authorization"] = "Basic " + self.site_auth
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        return headers

    @property
    def _team_basic(self) -> str:
        """TeamBasic (CLIENT_ID:CLIENT_SECRET) — только на сервере, не в браузере."""
        raw = f"{self._client_id}:{self._client_secret}".encode("utf-8")
        return base64.b64encode(raw).decode("ascii")

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self._timeout,
            verify=self._verify,
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
        )

    @staticmethod
    def _map_error(exc: Exception) -> StandError:
        if isinstance(exc, httpx.TimeoutException):
            return StandTimeout()
        if isinstance(exc, httpx.TransportError):
            return StandUnavailable()
        return StandUnavailable(str(exc)[:200] or "Сервис временно недоступен")

    async def _request(self, method: str, path: str, *, bearer: str | None = None, **kw) -> httpx.Response:
        try:
            async with self._client() as c:
                headers = self._headers(bearer)
                headers.update(kw.pop("headers", {}) or {})
                return await c.request(method, path, headers=headers, **kw)
        except httpx.TimeoutException as exc:
            raise StandTimeout() from exc
        except httpx.TransportError as exc:
            raise StandUnavailable() from exc

    @staticmethod
    def _raise_stand_error(response: httpx.Response) -> None:
        """Парсит ошибку стенда {'code', 'message'} и бросает StandError."""
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = body.get("code") if isinstance(body, dict) else None
        message = (body.get("message") if isinstance(body, dict) else None) or ""
        if isinstance(message, str) and any(word in message.casefold() for word in ("стенд", "хакатон", "enigma")):
            message = "Не удалось выполнить запрос. Попробуйте позже."
        raise StandError(response.status_code, code=code, message=message)

    # -- OAuth ------------------------------------------------------------------

    async def token_password(self, username: str, password: str) -> StandTokens:
        """TeamBasic-обмен пароля абонента на токены (grant_type=password)."""
        response = await self._request(
            "POST",
            "/oauth/token",
            headers={**self._headers(), "Authorization": "Basic " + self._team_basic},
            data={"grant_type": "password", "username": username, "password": password},
        )
        if response.status_code != 200:
            self._raise_stand_error(response)
        return StandTokens(**response.json())

    async def token_refresh(self, refresh_token: str) -> StandTokens:
        """Обмен refresh_token на новую пару (grant_type=refresh_token)."""
        response = await self._request(
            "POST",
            "/oauth/token",
            headers={**self._headers(), "Authorization": "Basic " + self._team_basic},
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        if response.status_code != 200:
            self._raise_stand_error(response)
        return StandTokens(**response.json())

    # -- чтение стенда ---------------------------------------------------------

    async def submit_handoff(self, access_token: str, payload: dict) -> str:
        response = await self._request("POST", "/handoff", bearer=access_token, json=payload)
        if not response.is_success:
            self._raise_stand_error(response)
        try:
            ticket = response.json()["ticket_id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise StandUnavailable() from exc
        if type(ticket) not in (int, str) or not str(ticket).strip():
            raise StandUnavailable()
        return str(ticket).strip()[:128]

    async def get_profile(self, access_token: str) -> ProfileSnapshot:
        """GET /profile с Bearer текущего абонента -> типизированный снимок."""
        response = await self._request("GET", "/profile", bearer=access_token)
        if response.status_code != 200:
            self._raise_stand_error(response)
        try:
            raw = response.json()
        except ValueError as exc:
            raise StandUnavailable("Не удалось получить данные профиля") from exc
        try:
            return ProfileSnapshot.model_validate(raw)
        except pydantic.ValidationError:
            # Кривые/недостающие поля не должны ронять агента: снимок с None-полями.
            return ProfileSnapshot()

    async def kb_search(self, access_token: str, query: str, limit: int = 5) -> list[KBArticle]:
        """GET /kb/search -> типизированные фрагменты статей."""
        response = await self._request(
            "GET", "/kb/search", bearer=access_token, params={"q": query, "limit": limit}
        )
        if response.status_code != 200:
            self._raise_stand_error(response)
        try:
            raw = response.json()
        except ValueError as exc:
            raise StandUnavailable("Не удалось получить справочные данные") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
            return []
        articles: list[KBArticle] = []
        for item in raw["results"]:
            if isinstance(item, dict):
                try:
                    articles.append(KBArticle.model_validate(item))
                except pydantic.ValidationError:
                    continue
        return articles
