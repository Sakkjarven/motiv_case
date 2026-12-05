"""Start the MOTIV demo at http://localhost:3000 using only local fixtures."""
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
from types import SimpleNamespace

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from agent.chat_evidence import collect_evidence
from agent.contracts import StandError
from agent.db import Database
from agent.dialog_turn import DialogPorts
from agent.main import create_app
from agent.model_client import ModelError


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")
DEMO_SMS = "123456"


async def unavailable_model(_messages, **_kwargs):
    raise ModelError("not_configured", "В демонстрации используется резервная формулировка.")


class DemoStand:
    def __init__(self):
        fixtures = ROOT / "agent" / "tests" / "fixtures"
        self.profiles = {
            "9000000001": json.loads((fixtures / "profile_restriction.json").read_text(encoding="utf-8")),
            "9000000003": json.loads((fixtures / "profile_status3.json").read_text(encoding="utf-8")),
        }
        self.articles = json.loads((fixtures / "kb_search.json").read_text(encoding="utf-8"))["results"]
        self.tokens = {}
        self.pending = {}
        yesterday = datetime.now(timezone(timedelta(hours=5))).date() - timedelta(days=1)
        for number, profile in self.profiles.items():
            profile["owner"]["msisdn"] = number
            operations = profile["detalization"].setdefault("operations", [])
            operations.extend([
                {"id": 6661, "type": "call", "price": 13, "name": "Звонок по России",
                 "date": datetime.combine(yesterday, time(14, 30)).isoformat()},
                {"id": 6662, "type": "sms", "price": 4, "name": "Исходящее SMS",
                 "date": datetime.combine(yesterday, time(11)).isoformat()},
            ])

    def account(self, token):
        if token not in self.tokens:
            raise StandError(401, 10121, "Войдите под тестовым номером.")
        return self.tokens[token]

    def request_account(self, authorization):
        try:
            return self.account(authorization.removeprefix("Bearer "))
        except StandError as exc:
            raise HTTPException(exc.status, exc.message) from exc

    async def token_password(self, username, password):
        if username not in self.profiles or password != "motiv2026":
            raise StandError(401, 10121, "Выберите тестовый номер 9000000001 или 9000000003.")
        token = secrets.token_hex(24)
        self.tokens[token] = username
        return SimpleNamespace(access_token=token, refresh_token=None, expires_in=86400)

    async def get_profile(self, token):
        return SimpleNamespace(owner_id=self.account(token))

    @asynccontextmanager
    async def open_reads(self, _url, authorization):
        yield DemoReads(self.profiles[self.request_account(authorization)], self.articles)


class DemoReads:
    def __init__(self, profile, articles):
        self.profile = profile
        self.articles = articles

    async def read_profile(self):
        return self.profile

    async def search_evidence_kb(self, _query):
        return self.articles


def create_demo_app():
    stand = DemoStand()
    app = create_app(
        stand=stand, db=Database(":memory:"), cookie_secure=False, dialog_reads=stand.open_reads,
        dialog_ports=DialogPorts(unavailable_model, collect_evidence, None),
    )
    app.state.allowed_origins = ORIGINS

    @app.get("/profile")
    async def get_profile(request: Request):
        return stand.profiles[stand.request_account(request.headers.get("Authorization", ""))]

    @app.post("/services/check")
    async def check_service(request: Request):
        account = stand.request_account(request.headers.get("Authorization", ""))
        body = await request.json()
        action = body.get("action")
        offer = next(
            (item for item in stand.profiles[account]["available_services"] if item["id"] == body.get("service_id")), {}
        )
        allowed = (
            action == "activate" and offer.get("is_active") is False and offer.get("can_activate") is True
            or action == "deactivate" and offer.get("is_active") is True and offer.get("can_deactivate") is True
        )
        if not allowed:
            raise HTTPException(409, "Действие недоступно для тестового профиля.")
        query_id = secrets.token_hex(12)
        stand.pending[query_id] = (account, offer, action)
        return {"query_id": query_id}

    @app.post("/services/confirm")
    async def confirm_service(request: Request):
        account = stand.request_account(request.headers.get("Authorization", ""))
        body = await request.json()
        query_id = body.get("query_id")
        if not isinstance(query_id, str):
            raise HTTPException(400, "Сначала запросите тестовый код.")
        pending = stand.pending.get(query_id)
        if not pending or pending[0] != account or body.get("verify_code") != DEMO_SMS:
            raise HTTPException(400, "Код не подходит. В деморежиме используется 123456.")
        _, offer, action = stand.pending.pop(query_id)
        offer["is_active"] = action == "activate"
        return {"ok": True, "message": "Изменение сохранено в тестовом профиле."}

    @app.get("/phone", response_class=HTMLResponse)
    async def demo_phone():
        return f'<meta charset="utf-8"><h1>Тестовое SMS</h1><p>Код подтверждения <strong>{DEMO_SMS}</strong></p>'

    app.mount("/", StaticFiles(directory=APP / "build", html=True))
    return app


def main():
    with socket.socket() as listener:
        if listener.connect_ex(("127.0.0.1", 3000)) == 0:
            raise SystemExit("Port 3000 is already in use.")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        raise SystemExit("Install Node.js with npm to build the frontend.")
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith("REACT_APP_") and name not in {"CLIENT_SECRET", "LLM_API_KEY", "STAND_SITE_AUTH"}
    }
    env.update(REACT_APP_STAND_URL="", REACT_APP_AGENT_URL="/api/chat", REACT_APP_CHAT_PREVIEW="0")
    if not (APP / "node_modules" / "react-scripts").is_dir():
        subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=APP, env=env, check=True)
    subprocess.run([npm, "run", "build"], cwd=APP, env=env, check=True)
    print("MOTIV demo: http://localhost:3000", flush=True)
    uvicorn.run(create_demo_app(), host="127.0.0.1", port=3000)


if __name__ == "__main__":
    main()
