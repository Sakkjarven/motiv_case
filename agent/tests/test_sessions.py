"""Тесты SS-1: серверные сессии (login/bootstrap/refresh/logout, cookie, CSRF)."""
from __future__ import annotations

import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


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
