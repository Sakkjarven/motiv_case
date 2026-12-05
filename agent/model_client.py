"""Клиент OpenAI-совместимого API. Для GigaChat ключ обменивается на токен."""
import asyncio
import os
import ssl
import time
import uuid
from functools import cache
from pathlib import Path

import httpx


LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
GIGACHAT_BASE_URL = "https://api.giga.chat/v1"
GIGACHAT_OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"


@cache
def _gigachat_tls() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=Path(__file__).parent / "certs" / "russian_trusted_root_ca.pem")
    return context


class _GigaChatTokens:
    def __init__(self):
        self._token = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self, client: httpx.AsyncClient, rejected: str | None = None) -> str:
        async with self._lock:
            if self._token != rejected and time.time() + 60 < self._expires_at:
                return self._token

            response = await client.post(
                GIGACHAT_OAUTH_URL,
                headers={
                    "Authorization": f"Basic {LLM_API_KEY}",
                    "RqUID": str(uuid.uuid4()),
                    "Accept": "application/json",
                },
                data={"scope": "GIGACHAT_API_PERS"},
                timeout=15,
            )
            if not response.is_success:
                raise RuntimeError(
                    f"GigaChat не выдал токен (HTTP {response.status_code}). "
                    "Проверьте ключ авторизации в LLM_API_KEY и доступ GIGACHAT_API_PERS."
                )
            try:
                data = response.json()
                token = data["access_token"]
                expires_at = float(data["expires_at"])
                if not isinstance(token, str) or not token:
                    raise ValueError("empty token")
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("В ответе GigaChat OAuth отсутствует токен или срок действия.") from exc
            # В ответах OAuth встречается Unix-время в миллисекундах и в секундах.
            self._expires_at = expires_at / 1000 if expires_at >= 10**12 else expires_at
            self._token = token
            return token


_gigachat_tokens = _GigaChatTokens()


async def llm(messages: list[dict]) -> str:
    if not LLM_BASE_URL or not LLM_MODEL:
        raise RuntimeError("Задайте LLM_BASE_URL и LLM_MODEL в .env")
    is_gigachat = LLM_BASE_URL == GIGACHAT_BASE_URL
    if is_gigachat and not LLM_API_KEY:
        raise RuntimeError("Вставьте ключ авторизации из личного кабинета GigaChat в LLM_API_KEY в .env")

    payload = {"model": LLM_MODEL, "messages": messages, "temperature": 0.2}
    try:
        async with httpx.AsyncClient(
            base_url=LLM_BASE_URL,
            timeout=120,
            verify=_gigachat_tls() if is_gigachat else True,
        ) as client:
            token = await _gigachat_tokens.get(client) if is_gigachat else LLM_API_KEY
            for attempt in range(2):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                response = await client.post("chat/completions", headers=headers, json=payload)
                if response.status_code != 401 or not is_gigachat or attempt == 1:
                    break
                token = await _gigachat_tokens.get(client, rejected=token)
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"] or ""
    except httpx.HTTPStatusError as exc:
        if is_gigachat:
            raise RuntimeError(f"GigaChat вернул HTTP {exc.response.status_code} для модели {LLM_MODEL}.") from exc
        raise RuntimeError(f"Модель ответила ошибкой {exc.response.status_code}: {exc.response.text[:200]}") from exc
    except httpx.RequestError as exc:
        raise RuntimeError(f"Не удалось подключиться к {exc.request.url.host}: {exc}") from exc
