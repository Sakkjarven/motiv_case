"""Тесты адаптера стенда: типизация, нормализация ошибок, таймауты."""
from __future__ import annotations

import pathlib
import sys

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from contracts import StandError, StandTimeout, StandUnavailable  # noqa: E402
from stand_client import StandClient  # noqa: E402

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def make_client(handler) -> StandClient:
    return StandClient(
        base_url="https://stand.test",
        site_auth="",
        client_id="team05",
        client_secret="secret",
        transport=httpx.MockTransport(handler),
    )


async def test_token_password_success():
    from urllib.parse import parse_qs

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        return httpx.Response(200, json={
            "access_token": "tok-x", "refresh_token": "rt-x", "expires_in": 4999,
        })

    client = make_client(handler)
    tokens = await client.token_password("9000000001", "motiv2026")
    assert tokens.access_token == "tok-x"
    assert tokens.refresh_token == "rt-x"
    assert tokens.expires_in == 4999
    assert seen["body"] == {
        "grant_type": "password", "username": "9000000001", "password": "motiv2026",
    }
    assert seen["auth"].startswith("Basic ")  # TeamBasic на сервере


async def test_token_password_error_normalized():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": 10110, "message": "Абонент не найден"})

    with pytest.raises(StandError) as exc:
        await make_client(handler).token_password("9000000001", "bad")
    assert exc.value.status == 400
    assert exc.value.code == 10110
    assert "Абонент не найден" in exc.value.message


async def test_get_profile_typed():
    from conftest import load_fixture

    profile_fixture = load_fixture("profile_status3.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer tok-9000000003"
        return httpx.Response(200, json=profile_fixture)

    snapshot = await make_client(handler).get_profile("tok-9000000003")
    assert snapshot.owner_id == "9000000003"
    assert snapshot.owner.full_name == profile_fixture["owner"]["full_name"]
    assert snapshot.owner.full_name  # ФИО из доверенного источника
    assert snapshot.regional_restriction is False
    assert snapshot.roaming.status_id == 3  # абонплата не списана
    abon = snapshot.roaming.tariff["constructor"]["abon"]
    assert abon == "313"
    balance = sum(b.sum for b in snapshot.billing.balance)
    assert balance == 120.0
    gb = [r for r in snapshot.billing.resourcePack if r.unit_name == "Гб"]
    assert gb[0].volume == 0


async def test_get_profile_bad_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 10121, "message": "Токен истёк"})

    with pytest.raises(StandError) as exc:
        await make_client(handler).get_profile("bad")
    assert exc.value.status == 401
    assert exc.value.code == 10121


async def test_get_profile_malformed_no_crash():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"billing": {"balance": "не список"}})

    snapshot = await make_client(handler).get_profile("tok")
    assert snapshot.owner is None  # кривые поля не роняют агента


async def test_timeout_mapped():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("стенд молчит")

    with pytest.raises(StandTimeout):
        await make_client(handler).get_profile("tok")


async def test_unavailable_mapped():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет сети")

    with pytest.raises(StandUnavailable):
        await make_client(handler).get_profile("tok")


async def test_kb_search_typed():
    from conftest import load_fixture

    kb_fixture = load_fixture("kb_search.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("q") == "интернет"
        return httpx.Response(200, json=kb_fixture)

    articles = await make_client(handler).kb_search("tok", "интернет", limit=3)
    assert len(articles) == len(kb_fixture["results"])
    assert all(a.title for a in articles)
