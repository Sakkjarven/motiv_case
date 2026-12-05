"""Пример бэкенда агента: показывает протокол «приложение ↔ агент ↔ стенд». Кейс НЕ решает.

    POST /chat  {message, history}  Authorization: Bearer <токен абонента>  →  SSE-поток событий
    POST /chat/proactive            (необязательно) подсказка на главном экране

Замените handle() своей логикой: классификатор намерений, правила диагностики, LLM и т. д.
Токен абонента пробрасывается на стенд как есть — агент видит только этого абонента.
Модель — ваша: любая с OpenAI-совместимым интерфейсом (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL в .env).
"""
import json
import os

import httpx
from fastapi import FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

if __package__:
    from .model_client import llm
else:
    from model_client import llm

STAND_URL = os.getenv("STAND_URL", "http://localhost:8080").rstrip("/")

app = FastAPI(title="Пример агента")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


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
    """Асинхронный генератор событий. Здесь будет ваш агент."""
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
    # ВНИМАНИЕ: модель иногда отвечает чушью (китайский текст, обрыв, зацикливание, чужие цифры…).
    # Здесь ответ показывается как есть — проверить его и не пропустить мусор к абоненту — ваша задача.
    yield {"type": "message", "text": (
        f"Это пример агента. Абонент: **{profile['owner']['full_name']}**. "
        f"Статья: «{top['title'] if top else 'не найдена'}».\n\n{answer}")}


@app.post("/chat")
async def chat(body: ChatIn, authorization: str = Header(...)):
    async def stream():
        try:
            async for ev in handle(body, authorization):
                yield sse(ev)
        except httpx.HTTPStatusError as e:   # ошибка стенда (ошибки модели приходят как RuntimeError из llm())
            yield sse({"type": "error", "text": f"Стенд ответил ошибкой: {e.response.text[:200]}"})
        except Exception as e:  # noqa: BLE001
            yield sse({"type": "error", "text": f"Ошибка агента: {e}"})
    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/chat/proactive")
async def proactive(authorization: str = Header(...)):
    return None   # верните {"title", "text", "message", "button"}, чтобы показать плашку на главной


@app.get("/health")
def health():
    return {"ok": True}
