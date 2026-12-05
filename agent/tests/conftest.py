"""Общие фикстуры тестов: фейковый стенд, временная БД, приложение и клиент."""
from __future__ import annotations

import json
import pathlib
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

# Модули агента лежат на уровень выше (agent/).
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

# Токены, которые выдаёт фейковый стенд: access = "tok-<номер абонента>"
SUBSCRIBER_PROFILE = {
    "tok-9000000001": "profile_restriction.json",
    "tok-9000000003": "profile_status3.json",
}


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def stand_transport() -> httpx.MockTransport:
    """Стенд-фейк: /oauth/token, /profile, /kb/search + типовые ошибки."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path

        if path == "/oauth/token":
            auth = request.headers.get("Authorization", "")
            assert auth.startswith("Basic "), "TeamBasic обязателен на /oauth/token"
            from urllib.parse import parse_qs

            data = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            if data.get("grant_type") == "password":
                username, password = data.get("username"), data.get("password")
                if username in {"9000000001", "9000000003"} and password == "motiv2026":
                    return httpx.Response(200, json={
                        "access_token": f"tok-{username}", "refresh_token": "rt-1",
                        "expires_in": 4999, "token_type": "bearer", "scope": "trust",
                    })
                return httpx.Response(400, json={"code": 10110, "message": "Абонент не найден или пароль неверен"})
            if data.get("grant_type") == "refresh_token":
                if data.get("refresh_token") == "rt-1":
                    return httpx.Response(200, json={
                        "access_token": "tok-refreshed", "refresh_token": "rt-2",
                        "expires_in": 4999, "token_type": "bearer", "scope": "trust",
                    })
                return httpx.Response(401, json={"code": 10121, "message": "Refresh-токен неверен или истёк"})
            return httpx.Response(400, json={"code": 10110, "message": "Неизвестный grant_type"})

        if path == "/profile":
            bearer = request.headers.get("Authorization", "")
            token = bearer.removeprefix("Bearer ")
            fname = SUBSCRIBER_PROFILE.get("tok-9000000003" if token == "tok-refreshed" else token)
            if not fname:
                return httpx.Response(401, json={"code": 10121, "message": "Токен истёк, войдите заново"})
            return httpx.Response(200, json=load_fixture(fname))

        if path == "/kb/search":
            return httpx.Response(200, json=load_fixture("kb_search.json"))

        return httpx.Response(404, json={"code": 10110, "message": "Не найдено"})

    return httpx.MockTransport(handler)


@pytest.fixture
def tmp_db(tmp_path) -> "Database":
    from db import Database

    return Database(tmp_path / "agent.db")


@pytest.fixture
def app(tmp_db, monkeypatch):
    import main as main_mod
    from stand_client import StandClient

    stand = StandClient(
        base_url="https://stand.test",
        site_auth="",
        client_id="team05",
        client_secret="secret",
        transport=stand_transport(),
    )
    application = main_mod.create_app(stand=stand, db=tmp_db, cookie_secure=False)
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def client_factory(app):
    """Свежий клиент на каждый вызов — для тестов с двумя владельцами."""
    def _make():
        return TestClient(app)

    return _make


def login(client, username: str = "9000000003") -> None:
    r = client.post("/session/login", json={"username": username, "password": "motiv2026"})
    assert r.status_code == 200, r.text


@pytest.fixture
def owner_a(client):
    """Логин абонента 9000000003 (причина 3)."""
    login(client, "9000000003")
    return client


@pytest.fixture
def owner_b(client):
    """Логин абонента 9000000001 (белые списки)."""
    login(client, "9000000001")
    return client
