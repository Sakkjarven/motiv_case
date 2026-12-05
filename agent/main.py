"""Бэкенд агента: пример протокола «приложение ↔ агент ↔ стенд» + слой «Стенд и сессии».

    POST /chat            (пример, владение backend-chat)  →  SSE-поток событий
    POST /chat/proactive  (необязательно) подсказка на главном экране

Новое (ветка codex/stand-session, SS-1/SS-2):
    POST /session/login|bootstrap|refresh|logout   — серверные сессии (TeamBasic на сервере)
    GET|POST /conversations, GET /conversations/{id} — диалоги в SQLite с проверкой владельца

Маршруты монтируются и без префикса, и с /api: за nginx браузер ходит по /api,
локально можно обращаться напрямую.
"""
import json
import os

import httpx
from fastapi import FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import session_routes
import conversations as conversations_mod
from conversations import SqliteConversationRepository
from db import Database
from model_client import llm
from sessions import SessionService, SessionStore
from stand_client import StandClient

STAND_URL = os.getenv("STAND_URL", "http://localhost:8080").rstrip("/")
STAND_SITE_AUTH = os.getenv("STAND_SITE_AUTH", "")
CLIENT_ID = os.getenv("CLIENT_ID", "")
CLIENT_SECRET = os.getenv("CLIENT_SECRET", "")
DATABASE_PATH = os.getenv("DATABASE_PATH", "agent.db")
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "").strip().lower() in (
    "1", "true", "yes", "on",
)
# TLS к стенду: по умолчанию системное доверие (certifi). Сертификат НУЦ Минцифры
# нужен только GigaChat (model_client). Можно переопределить файлом: STAND_VERIFY=/путь/ca.pem
STAND_VERIFY: bool | str = True
_verify_override = os.getenv("STAND_VERIFY", "").strip()
if _verify_override.lower() in ("0", "false", "no"):
    STAND_VERIFY = False
elif _verify_override:
    STAND_VERIFY = _verify_override


def create_app(
    stand: StandClient | None = None,
    db: Database | None = None,
    cookie_secure: bool | None = None,
) -> FastAPI:
    """Точка сборки: адаптеры, сервисы и маршруты. Тесты подставляют фейки."""
    app = FastAPI(title="Агент поддержки Мотив")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=True,
    )

    db = db or Database(DATABASE_PATH)
    stand = stand or StandClient(
        base_url=STAND_URL,
        site_auth=STAND_SITE_AUTH,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        verify=STAND_VERIFY,
    )

    app.state.db = db
    app.state.stand = stand
    app.state.session_service = SessionService(SessionStore(db), stand)
    app.state.conversations = SqliteConversationRepository(db)
    app.state.cookie_secure = (
        SESSION_COOKIE_SECURE if cookie_secure is None else cookie_secure
    )

    # Внутренние маршруты — тот же путь без префикса /api (за nginx) и с ним (локально).
    for prefix in ("", "/api"):
        app.include_router(session_routes.router, prefix=prefix)
        app.include_router(conversations_mod.router, prefix=prefix)

    return app


app = create_app()


# ---------------------------------------------------------------------------
# Пример /chat (владение backend-chat; здесь сохранён без изменений)
# ---------------------------------------------------------------------------

class ChatIn(BaseModel):
    message: str
    history: list[dict] = []


def sse(ev: dict) -> str:
    return f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"


async def stand(method: str, path: str, token: str, **kw) -> dict:
    async with httpx.AsyncClient(base_url=STAND_URL, timeout=15) as c:
        r = await c.request(method, path, headers={"Authorization": token}, **kw)
        r.raise_for_status()
        return r.json()


async def handle(msg: ChatIn, token: str):
    """Асинхронный генератор событий. Здесь будет агент (backend-chat)."""
    yield {"type": "status", "label": "Получаю данные абонента…"}
    profile = await stand("GET", "/profile", token)
    yield {"type": "status", "label": "Ищу в базе знаний…"}
    kb = await stand("GET", "/kb/search", token, params={"q": msg.message, "limit": 1})
    top = kb["results"][0] if kb["results"] else None
    yield {"type": "status", "label": "Формулирую ответ…"}
    answer = await llm([
        {"role": "system", "content": "Ты ассистент поддержки оператора Мотив. Отвечай кратко, по-русски, "
                                      "только по тексту статьи."},
        {"role": "user", "content": f"Статья: {top['text'] if top else 'нет'}\n\nВопрос абонента: {msg.message}"},
    ])
    yield {"type": "message", "text": (
        f"Это пример агента. Абонент: **{profile['owner']['full_name']}**. "
        f"Статья: «{top['title'] if top else 'не найдена'}».\n\n{answer}")}


@app.post("/chat")
async def chat(body: ChatIn, authorization: str = Header(...)):
    async def stream():
        try:
            async for ev in handle(body, authorization):
                yield sse(ev)
        except httpx.HTTPStatusError as e:
            yield sse({"type": "error", "text": f"Стенд ответил ошибкой: {e.response.text[:200]}"})
        except Exception as e:  # noqa: BLE001
            yield sse({"type": "error", "text": f"Ошибка агента: {e}"})
    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/chat/proactive")
async def proactive(authorization: str = Header(...)):
    return None


@app.get("/health")
def health():
    return {"ok": True}
