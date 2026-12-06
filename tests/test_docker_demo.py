"""Public Docker demo uses isolated synthetic accounts and confirmed actions."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from demo.stand import demo_routes


def stand(path):
    app = FastAPI()
    app.include_router(demo_routes(path))
    return TestClient(app)


def login(client, number):
    response = client.post("/oauth/token", data={
        "grant_type": "password", "username": number, "password": "motiv2026",
    })
    response.raise_for_status()
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def test_topup_is_confirmed_once_and_survives_restart(tmp_path):
    path = tmp_path / "demo.db"
    with stand(path) as client:
        payer = login(client, "9000000003")
        other = login(client, "9000000011")
        payment = client.post("/payment/link", json={"amount": 193.01}, headers=payer).json()
        assert client.get("/profile", headers=payer).json()["billing"]["balance"][0]["sum"] == 120
        assert client.post(payment["url"], headers=other).status_code == 404
        assert client.post(payment["url"], headers=payer).json()["status"] == "paid"
    with stand(path) as client:
        assert client.post(payment["url"], headers=payer).json()["status"] == "paid"
        profile = client.get("/profile", headers=payer).json()
        assert profile["billing"]["balance"][0]["sum"] == 0.01
        assert profile["payment_limit"]["topped_up_rub"] == 193.01
        assert profile["roaming"]["status_id"] != 3


def test_subscription_requires_owner_and_code(tmp_path):
    with stand(tmp_path / "demo.db") as client:
        owner = login(client, "9000000011")
        other = login(client, "9000000010")
        choice = {"service_id": 2101, "action": "deactivate"}
        key = client.post("/services/check", json=choice, headers=owner).json()["query_id"]
        body = {"query_id": key, "verify_code": "123456"}
        assert client.post("/services/confirm", json=body, headers=other).status_code == 400
        assert client.post("/services/confirm", json=dict(body, verify_code="wrong"), headers=owner).status_code == 400
        assert client.post("/services/confirm", json=body, headers=owner).json()["ok"]
        assert client.post("/services/confirm", json=body, headers=owner).status_code == 400
        profile = client.get("/profile", headers=owner).json()
        assert not next(item for item in profile["available_services"] if item["id"] == 2101)["is_active"]
