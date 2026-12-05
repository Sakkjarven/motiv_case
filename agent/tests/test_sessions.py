"""Тесты SS-1: серверные сессии (login/bootstrap/refresh/logout, cookie, CSRF)."""
from __future__ import annotations

import asyncio
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sessions import SessionRefreshInProgress  # noqa: E402


def test_login_sets_cookie_and_returns_token(client):
    r = client.post("/session/login", json={"username": "9000000003", "password": "motiv2026"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["access_token"] == "tok-9000000003"
    assert body["expires_in"] > 0
    assert client.cookies.get("motiv_session")
    assert "HttpOnly" in r.headers.get("set-cookie", "")
    assert "SameSite=Lax" in r.headers.get("set-cookie", "")


def test_login_wrong_password_401(client):
    r = client.post("/session/login", json={"username": "9000000003", "password": "wrong"})
    assert r.status_code == 401
    assert "пароль" in r.json()["detail"].lower()


def test_bootstrap_valid_token(client):
    r = client.post("/session/bootstrap", json={"access_token": "tok-9000000001"})
    assert r.status_code == 200, r.text
    assert r.json()["access_token"] == "tok-9000000001"
    assert client.cookies.get("motiv_session")


def test_bootstrap_invalid_token_401(client):
    r = client.post("/session/bootstrap", json={"access_token": "not-a-stand-token"})
    assert r.status_code == 401


def test_refresh_requires_csrf(owner_a):
    r = owner_a.post("/session/refresh")
    assert r.status_code == 403, r.text  # без заголовка X-Session-Id


def test_refresh_with_csrf_returns_new_token(owner_a):
    session_id = owner_a.cookies.get("motiv_session")
    r = owner_a.post("/session/refresh", headers={"X-Session-Id": session_id})
    assert r.status_code == 200, r.text
    assert r.json()["access_token"] == "tok-refreshed"


def test_refresh_rejects_token_for_another_subscriber(owner_a, monkeypatch):
    import asyncio

    stand = owner_a.app.state.stand
    foreign = asyncio.run(stand.token_password("9000000001", "motiv2026"))

    async def refresh(_token):
        return foreign

    monkeypatch.setattr(stand, "token_refresh", refresh)
    session_id = owner_a.cookies.get("motiv_session")
    response = owner_a.post("/session/refresh", headers={"X-Session-Id": session_id})
    assert response.status_code == 401
    assert "tok-9000000001" not in response.text
    assert owner_a.get("/session").status_code == 401


def test_refresh_wrong_csrf_value_403(owner_a):
    r = owner_a.post("/session/refresh", headers={"X-Session-Id": "foreign-session"})
    assert r.status_code == 403


def test_refresh_in_progress_429(owner_a, tmp_db):
    session_id = owner_a.cookies.get("motiv_session")
    # Прямой доступ к файлу БД в обход event loop: помечаем обмен как идущий.
    import sqlite3

    conn = sqlite3.connect(tmp_db.path)
    conn.execute(
        "UPDATE sessions SET refreshing_until = ? WHERE id = ?",
        (time.time() + 30, session_id),
    )
    conn.commit()
    conn.close()

    r = owner_a.post("/session/refresh", headers={"X-Session-Id": session_id})
    assert r.status_code == 429


def test_logout_clears_session(owner_a):
    session_id = owner_a.cookies.get("motiv_session")
    r = owner_a.post("/session/logout", headers={"X-Session-Id": session_id})
    assert r.status_code == 200
    # повторный refresh той же сессии — 401
    r2 = owner_a.post("/session/refresh", headers={"X-Session-Id": session_id})
    assert r2.status_code == 401


def test_refresh_without_session_401(client):
    assert client.post("/session/refresh").status_code == 401
    assert client.post("/session/logout").status_code == 401


def test_login_response_does_not_contain_refresh_token(client):
    r = client.post("/session/login", json={"username": "9000000003", "password": "motiv2026"})
    body = r.json()
    assert "refresh_token" not in body
    assert "rt-1" not in r.text


def test_api_prefix_mounted(client):
    """За nginx браузер ходит по /api — маршруты должны работать и с префиксом."""
    r = client.post("/api/session/login", json={"username": "9000000001", "password": "motiv2026"})
    assert r.status_code == 200


def test_browser_can_restore_refresh_and_end_session_without_reading_cookie(owner_a):
    origin = "http://localhost:3000"
    owner_a.app.state.allowed_origins = (origin,)
    restored = owner_a.get("/session")
    assert restored.status_code == 200
    assert restored.headers["Cache-Control"] == "no-store"
    assert restored.json()["access_token"] == "tok-9000000003"
    assert "refresh_token" not in restored.json()

    refreshed = owner_a.post("/session/refresh", headers={"Origin": origin})
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"] == "tok-refreshed"
    assert owner_a.post("/session/logout", headers={"Origin": origin}).status_code == 200
    assert owner_a.get("/session").status_code == 401


def test_explicit_foreign_origin_never_falls_back_to_matching_session_id(owner_a):
    owner_a.app.state.allowed_origins = ("http://localhost:3000",)
    headers = {"Origin": "https://foreign.invalid", "X-Session-Id": owner_a.cookies.get("motiv_session")}
    assert owner_a.post("/session/login", headers=headers, json={
        "username": "9000000001", "password": "motiv2026",
    }).status_code == 403
    assert owner_a.post("/session/bootstrap", headers=headers, json={"access_token": "tok-9000000001"}).status_code == 403
    assert owner_a.post("/session/refresh", headers=headers).status_code == 403
    assert owner_a.post("/session/logout", headers=headers).status_code == 403
    assert owner_a.get("/session").json()["access_token"] == "tok-9000000003"


async def test_concurrent_refresh_exchanges_once(app, monkeypatch):
    service = app.state.session_service
    session = await service.login("9000000003", "motiv2026")
    original_refresh = service.stand.token_refresh
    started = asyncio.Event()
    release = asyncio.Event()
    attempted = []

    async def delayed_refresh(token):
        attempted.append(token)
        started.set()
        await release.wait()
        return await original_refresh(token)

    monkeypatch.setattr(service.stand, "token_refresh", delayed_refresh)
    first = asyncio.create_task(service.refresh(session.id))
    await started.wait()
    try:
        with pytest.raises(SessionRefreshInProgress) as second:
            await service.refresh(session.id)
        assert second.value.status == 429
    finally:
        release.set()
    assert (await first).access_token == "tok-refreshed"
    assert len(attempted) == 1
