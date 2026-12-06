"""Клиент OpenAI-совместимого API. Для GigaChat ключ обменивается на токен."""
import asyncio
import logging
import math
import os
import ssl
import time
import uuid
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import httpx


LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
GIGACHAT_BASE_URL = "https://api.giga.chat/v1"
GIGACHAT_OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
logger = logging.getLogger(__name__)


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
                if not isinstance(token, str) or not token or not math.isfinite(expires_at):
                    raise ValueError("empty token")
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("В ответе GigaChat OAuth отсутствует токен или срок действия.") from exc
            # В ответах OAuth встречается Unix-время в миллисекундах и в секундах.
            self._expires_at = expires_at / 1000 if expires_at >= 10**12 else expires_at
            self._token = token
            return token


_gigachat_tokens = _GigaChatTokens()


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    elapsed_ms: float
    usage: TokenUsage | None


class ModelError(RuntimeError):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def check_configuration() -> None:
    if not LLM_BASE_URL or not LLM_MODEL:
        raise ModelError("not_configured", "Задайте LLM_BASE_URL и LLM_MODEL в окружении.")
    if LLM_BASE_URL == GIGACHAT_BASE_URL and not LLM_API_KEY:
        raise ModelError("not_configured", "Задайте ключ авторизации GigaChat в LLM_API_KEY.")


def _usage(raw: object) -> TokenUsage | None:
    if not isinstance(raw, dict):
        return None

    def count(key: str) -> int | None:
        value = raw.get(key)
        return value if type(value) is int and value >= 0 else None

    prompt = count("prompt_tokens")
    completion = count("completion_tokens")
    total = count("total_tokens")
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    return TokenUsage(prompt, completion, total) if any(
        item is not None for item in (prompt, completion, total)
    ) else None


async def complete(
    messages: list[dict], *, timeout: float = 120, temperature: float = 0.2, max_tokens: int | None = None,
) -> Completion:
    started = time.monotonic()
    status = "error"
    usage = None
    model = LLM_MODEL
    try:
        check_configuration()
        # A single deadline covers OAuth and a possible refresh plus retry.
        async with asyncio.timeout(timeout):
            data = await _request_completion(messages, timeout, temperature, max_tokens)
        message = data["choices"][0]["message"]
        if not isinstance(message, dict) or message.get("tool_calls") or message.get("function_call"):
            raise ValueError("tool invocation is not available in this client")
        reply = message.get("content")
        if reply is not None and not isinstance(reply, str):
            raise ValueError("invalid message content")
        reported_model = data.get("model")
        if isinstance(reported_model, str) and reported_model.isprintable() and 0 < len(reported_model) <= 128:
            model = reported_model
        usage = _usage(data.get("usage"))
        status = "ok"
        return Completion(reply or "", model, (time.monotonic() - started) * 1000, usage)
    except ModelError as exc:
        status = exc.status
        raise
    except httpx.HTTPStatusError as exc:
        status = f"http_{exc.response.status_code}"
        raise ModelError(status, f"Модель вернула HTTP {exc.response.status_code}.") from None
    except (TimeoutError, httpx.TimeoutException):
        status = "timeout"
        raise ModelError(status, "Модель не ответила до истечения срока запроса.") from None
    except httpx.RequestError:
        status = "network_error"
        raise ModelError(status, "Не удалось подключиться к сервису модели.") from None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        status = "invalid_response"
        raise ModelError(status, "Сервис модели вернул некорректный ответ.") from None
    finally:
        logger.info(
            "llm_completion status=%s model=%s elapsed_ms=%.1f tokens=%s",
            status, model, (time.monotonic() - started) * 1000,
            usage.total_tokens if usage else None,
            extra={
                "llm_model": model,
                "llm_status": status,
                "llm_elapsed_ms": round((time.monotonic() - started) * 1000, 3),
                "llm_prompt_tokens": usage.prompt_tokens if usage else None,
                "llm_completion_tokens": usage.completion_tokens if usage else None,
                "llm_total_tokens": usage.total_tokens if usage else None,
            },
        )


async def _request_completion(
    messages: list[dict], timeout: float, temperature: float, max_tokens: int | None,
) -> dict:
    is_gigachat = LLM_BASE_URL == GIGACHAT_BASE_URL

    payload = {"model": LLM_MODEL, "messages": messages, "temperature": temperature}
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    async with httpx.AsyncClient(
        base_url=LLM_BASE_URL,
        timeout=timeout,
        verify=_gigachat_tls() if is_gigachat else True,
    ) as client:
        token = await _gigachat_tokens.get(client) if is_gigachat else LLM_API_KEY
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        refreshed = False
        attempt = 0
        while True:
            response = await client.post("chat/completions", headers=headers, json=payload)
            if response.status_code == 401 and is_gigachat and not refreshed:
                refreshed = True
                token = await _gigachat_tokens.get(client, rejected=token)
                headers = {"Authorization": f"Bearer {token}"}
                continue
            # GigaChat часто отвечает 429 при параллельных запросах: короткий
            # повтор обычно проходит и не оставляет пользователя без ответа.
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                attempt += 1
                await asyncio.sleep(0.25 * (2 ** (attempt - 1)))
                continue
            response.raise_for_status()
            return response.json()


async def llm(messages: list[dict]) -> str:
    """Compatibility entry point for the starter chat."""
    return (await complete(messages)).text
