"""Роутер сессий (SS-1).

  POST /session/login      {username, password}      -> access_token, expires_in + cookie
  POST /session/bootstrap  {access_token} из WebView -> access_token, expires_in + cookie
  POST /session/refresh    (cookie, CSRF-заголовок)  -> access_token, expires_in
  POST /session/logout     (cookie, CSRF-заголовок)  -> ok, cookie очищается

TeamBasic и refresh остаются на сервере. ID сессии — случайный, в HttpOnly-cookie
(SameSite=Lax, Secure под HTTPS). Изменяющие запросы из браузера проверяют Origin.
"""
from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

if __package__:
    from .sessions import SessionError, SessionRecord, SessionService
else:
    from sessions import SessionError, SessionRecord, SessionService

COOKIE_NAME = "motiv_session"
CSRF_HEADER = "X-Session-Id"

router = APIRouter(prefix="/session", tags=["session"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class BootstrapIn(BaseModel):
    access_token: str = Field(min_length=8, max_length=8192)


def _session_cookie(session_id: str, secure: bool) -> tuple[str, str]:
    cookie = (
        f"{COOKIE_NAME}={session_id}; HttpOnly; Path=/; SameSite=Lax; Max-Age=86400"
        + ("; Secure" if secure else "")
    )
    return "Set-Cookie", cookie


def _session_payload(session: SessionRecord, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    expires_in = max(0, int(session.access_expires_at - time.time()))
    return {"access_token": session.access_token, "expires_in": expires_in}


def _service(request: Request) -> SessionService:
    return request.app.state.session_service


def _secure(request: Request) -> bool:
    return bool(getattr(request.app.state, "cookie_secure", False))


def _check_origin(request: Request) -> bool:
    origin = request.headers.get("Origin")
    if origin is None:
        return False
    origins = getattr(request.app.state, "allowed_origins", ())
    if origin not in origins:
        raise HTTPException(status_code=403, detail="Ошибка проверки запроса (CSRF)")
    return True


def _session_id_or_401(request: Request) -> str:
    session_id = request.cookies.get(COOKIE_NAME)
    if not session_id:
        raise HTTPException(status_code=401, detail="Нужно войти")
    return session_id


def check_csrf(request: Request) -> None:
    session_id = _session_id_or_401(request)
    if _check_origin(request):
        return
    # Direct clients can prove possession when they have no browser Origin header.
    header = request.headers.get(CSRF_HEADER, "")
    if not header.isascii() or not session_id.isascii() or not secrets.compare_digest(header, session_id):
        raise HTTPException(status_code=403, detail="Ошибка проверки запроса (CSRF)")


async def require_session(request: Request) -> SessionRecord:
    session_id = _session_id_or_401(request)
    try:
        return await _service(request).active_session(session_id)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


@router.get("")
async def current_session(request: Request, response: Response):
    return _session_payload(await require_session(request), response)


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response):
    _check_origin(request)
    try:
        session = await _service(request).login(body.username, body.password)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    if previous := request.cookies.get(COOKIE_NAME):
        await _service(request).logout(previous)
    name, value = _session_cookie(session.id, _secure(request))
    response.headers.append(name, value)
    return _session_payload(session, response)


@router.post("/bootstrap")
async def bootstrap(body: BootstrapIn, request: Request, response: Response):
    _check_origin(request)
    try:
        session = await _service(request).bootstrap(body.access_token)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    if previous := request.cookies.get(COOKIE_NAME):
        await _service(request).logout(previous)
    name, value = _session_cookie(session.id, _secure(request))
    response.headers.append(name, value)
    return _session_payload(session, response)


@router.post("/refresh")
async def refresh(request: Request, response: Response):
    check_csrf(request)
    session_id = _session_id_or_401(request)
    try:
        session = await _service(request).refresh(session_id)
    except SessionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return _session_payload(session, response)


@router.post("/logout")
async def logout(request: Request, response: Response):
    check_csrf(request)
    session_id = _session_id_or_401(request)
    await _service(request).logout(session_id)
    response.headers.append(
        "Set-Cookie",
        f"{COOKIE_NAME}=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0"
        + ("; Secure" if _secure(request) else ""),
    )
    return {"ok": True}
