"""Роутер сессий (SS-1).

  POST /session/login      {username, password}      -> access_token, expires_in + cookie
  POST /session/bootstrap  {access_token} из WebView -> access_token, expires_in + cookie
  POST /session/refresh    (cookie, CSRF-заголовок)  -> access_token, expires_in
  POST /session/logout     (cookie, CSRF-заголовок)  -> ok, cookie очищается

TeamBasic и refresh остаются на сервере. ID сессии — случайный, в HttpOnly-cookie
(SameSite=Lax, Secure под HTTPS). Изменяющие запросы с cookie проверяются на CSRF
двойной отправкой: заголовок X-Session-Id обязан совпасть со значением cookie.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from sessions import SessionError, SessionService

COOKIE_NAME = "motiv_session"
CSRF_HEADER = "X-Session-Id"

router = APIRouter(prefix="/session", tags=["session"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class BootstrapIn(BaseModel):
    access_token: str = Field(min_length=8)


def _session_cookie(session_id: str, secure: bool) -> tuple[str, str]:
    cookie = (
        f"{COOKIE_NAME}={session_id}; HttpOnly; Path=/; SameSite=Lax; Max-Age=86400"
        + ("; Secure" if secure else "")
    )
    return "Set-Cookie", cookie


def _session_payload(session) -> dict:
    expires_in = max(0, int(session.access_expires_at - time.time()))
    return {"access_token": session.access_token, "expires_in": expires_in}


def _service(request: Request) -> SessionService:
    return request.app.state.session_service


def _secure(request: Request) -> bool:
    return bool(getattr(request.app.state, "cookie_secure", False))


def _check_csrf(request: Request, session_id: str) -> None:
    """Двойная отправка: заголовок обязан совпасть с cookie."""
    header = request.headers.get(CSRF_HEADER, "")
    if not header or header != session_id:
        raise HTTPException(status_code=403, detail="Ошибка проверки запроса (CSRF)")


def _session_id_or_401(request: Request) -> str:
    session_id = request.cookies.get(COOKIE_NAME)
    if not session_id:
        raise HTTPException(status_code=401, detail="Нужно войти")
    return session_id


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response):
    try:
        session = await _service(request).login(body.username, body.password)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    name, value = _session_cookie(session.id, _secure(request))
    response.headers.append(name, value)
    return _session_payload(session)


@router.post("/bootstrap")
async def bootstrap(body: BootstrapIn, request: Request, response: Response):
    try:
        session = await _service(request).bootstrap(body.access_token)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    name, value = _session_cookie(session.id, _secure(request))
    response.headers.append(name, value)
    return _session_payload(session)


@router.post("/refresh")
async def refresh(request: Request):
    session_id = _session_id_or_401(request)
    _check_csrf(request, session_id)
    try:
        session = await _service(request).refresh(session_id)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return _session_payload(session)


@router.post("/logout")
async def logout(request: Request, response: Response):
    session_id = _session_id_or_401(request)
    _check_csrf(request, session_id)
    await _service(request).logout(session_id)
    response.headers.append(
        "Set-Cookie",
        f"{COOKIE_NAME}=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0"
        + ("; Secure" if _secure(request) else ""),
    )
    return {"ok": True}
