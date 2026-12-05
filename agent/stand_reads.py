"""Read-only contract for the two Swagger endpoints owned by the chat agent."""
from contextlib import asynccontextmanager
from enum import StrEnum
import re
from urllib.parse import urlsplit

import httpx


class KnowledgeTopic(StrEnum):
    ROAMING = "роуминг"
    APN = "настройки точки доступа APN"
    TETHERING = "режим модема раздача мобильного интернета"
    WHITE_LIST = "белые списки ограничения мобильного интернета"
    SIM_COOLDOWN = "охлаждение SIM капча"


class StandProtocolError(RuntimeError):
    """The configured stand or its response does not match the chat contract."""


_BEARER = re.compile(r"Bearer ([A-Za-z0-9._~+/-]+={0,2})", re.IGNORECASE)


def is_bearer(header: str | None) -> bool:
    return bool(header and len(header) <= 8192 and _BEARER.fullmatch(header))


def _validate_base_url(url: str) -> str:
    parsed = urlsplit(url)
    local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname or not (parsed.scheme == "https" or local_http)
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
    ):
        raise StandProtocolError("STAND_URL must be an HTTPS origin or a local HTTP origin")
    return url.rstrip("/")


class StandReads:
    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def read_profile(self) -> dict:
        return self._object(await self._client.get("/profile"))

    async def search_kb(self, topic: KnowledgeTopic) -> list[dict]:
        if not isinstance(topic, KnowledgeTopic):
            raise TypeError("expected a supported knowledge topic")
        response = await self._client.get("/kb/search", params={"q": topic.value, "limit": 3})
        articles = self._object(response).get("results")
        if not isinstance(articles, list) or not all(isinstance(item, dict) for item in articles):
            raise StandProtocolError("invalid knowledge search result")
        return articles[:3]

    @staticmethod
    def _object(response: httpx.Response) -> dict:
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError:
            raise StandProtocolError("invalid response JSON") from None
        if not isinstance(data, dict):
            raise StandProtocolError("invalid response object")
        return data


@asynccontextmanager
async def open_stand_reads(base_url: str, bearer: str):
    if not is_bearer(bearer):
        raise StandProtocolError("invalid subscriber authorization")
    async with httpx.AsyncClient(
        base_url=_validate_base_url(base_url),
        headers={"Authorization": bearer},
        timeout=5.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        yield StandReads(client)
