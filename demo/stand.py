"""Offline demo of account reads, service confirmation and operator handoff."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from demo.profiles import NUMBERS, subscriber
from eval.acceptance import KB_ARTICLES


class Payment(BaseModel):
    amount: Decimal = Field(ge=1, le=15000, decimal_places=2)


def now():
    return datetime.now(timezone(timedelta(hours=5)))


def renew(data):
    for pack in data["billing"]["resourcePack"]:
        pack["volume"] = pack["nominal"]
    data["roaming"]["status_id"] = 1
    due = (now() + timedelta(days=30)).date()
    data["roaming"]["charge_date"] = due.isoformat()
    data["billing"]["tariff"]["tariffPlan"].update(
        lastChargeDate=now().strftime("%d.%m.%Y"), nextChargeDate=due.strftime("%d.%m.%Y"))


def debit(data, amount, name, service_id=None):
    balance = data["billing"]["balance"][0]
    balance["sum"] = float(Decimal(str(balance["sum"])) - amount)
    data["detalization"]["operations"].append(
        dict(type="fee", name=name, price=float(amount), service_id=service_id, date=now().isoformat()))


class ServiceChoice(BaseModel):
    service_id: int
    action: str


class Confirmation(BaseModel):
    query_id: str
    verify_code: str


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def demo_routes(path):
    router = APIRouter(include_in_schema=False)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS profiles (number TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, number TEXT NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS actions (
                id TEXT PRIMARY KEY, number TEXT NOT NULL, kind TEXT NOT NULL,
                value TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
            );
        """)

    def store():
        with closing(sqlite3.connect(path, check_same_thread=False)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def owner(authorization: str = Header(default=""), db=Depends(store)):
        row = db.execute("SELECT number FROM tokens WHERE hash=? AND expires>?",
                         (digest(authorization.removeprefix("Bearer ")), time.time())).fetchone()
        if not authorization.startswith("Bearer ") or row is None:
            raise HTTPException(401, "Войдите под тестовым номером.")
        return row["number"]

    def profile(db, number):
        row = db.execute("SELECT payload FROM profiles WHERE number=?", (number,)).fetchone()
        return json.loads(row[0]) if row else subscriber(number)

    def save(db, number, value):
        db.execute("INSERT OR REPLACE INTO profiles VALUES (?,?)", (number, json.dumps(value)))

    @router.post("/oauth/token")
    async def login(request: Request, db=Depends(store)):
        form = parse_qs((await request.body()).decode())
        number = form.get("username", [""])[0]
        if form.get("grant_type") != ["password"] or form.get("password") != ["motiv2026"]:
            return JSONResponse({"code": 10110, "message": "Проверьте номер и пароль."}, 400)
        errors = {"9000000012": (10003, "Номер отключён."), "9000000013": (10030, "Корпоративный номер.")}
        if number in errors:
            code, message = errors[number]
            return JSONResponse({"code": code, "message": message}, 403)
        if number not in NUMBERS:
            return JSONResponse({"code": 10110, "message": "Выберите тестовый номер из списка."}, 400)
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM tokens WHERE expires<=?", (time.time(),))
        db.execute("INSERT INTO tokens VALUES (?,?,?)", (digest(token), number, time.time() + 86400))
        return {"access_token": token, "expires_in": 86400}

    @router.get("/profile")
    def get_profile(number=Depends(owner), db=Depends(store)):
        return profile(db, number)

    @router.get("/kb/search")
    def search(q: str, limit: int = 5, number=Depends(owner)):
        text = q.casefold()
        topic = "roaming" if "роуминг" in text else "apn" if "apn" in text else ""
        return {"results": KB_ARTICLES.get(topic, [])[:max(0, min(limit, 5))]}

    @router.post("/services/check")
    def check(body: ServiceChoice, number=Depends(owner), db=Depends(store)):
        flag = {"activate": "can_activate", "deactivate": "can_deactivate"}.get(body.action)
        available = profile(db, number)["available_services"]
        if not any(row["id"] == body.service_id and row.get(flag) for row in available):
            raise HTTPException(409, "Изменение услуги недоступно.")
        key = secrets.token_hex(12)
        db.execute("INSERT INTO actions (id,number,kind,value) VALUES (?,?,'service',?)",
                   (key, number, body.model_dump_json()))
        return {"query_id": key}

    @router.post("/services/confirm")
    def confirm(body: Confirmation, number=Depends(owner), db=Depends(store)):
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT value FROM actions WHERE id=? AND number=? AND kind='service' AND status='pending'",
                         (body.query_id, number)).fetchone()
        if not row or body.verify_code != "123456":
            raise HTTPException(400, "Проверьте тестовый код или запросите новый.")
        change = ServiceChoice.model_validate_json(row["value"])
        data = profile(db, number)
        offer = next(x for x in data["available_services"] if x["id"] == change.service_id)
        enabled = change.action == "activate"
        if enabled == offer["is_active"]:
            raise HTTPException(409, "Услуга уже в выбранном состоянии.")
        if enabled:
            price = Decimal(str(offer["price_rub"]))
            if price > Decimal(str(data["billing"]["balance"][0]["sum"])) and price > 0:
                raise HTTPException(409, "Недостаточно средств на тестовом номере.")
            if price > 0:
                debit(data, price, offer["name"], change.service_id)
        if enabled and change.service_id == 1740:
            pack = next(x for x in data["billing"]["resourcePack"] if x["unit_name"] == "Гб")
            pack["volume"] += 3
        if enabled and change.service_id == 1249:
            renew(data)
        recurring = enabled and change.service_id not in {1740, 1249}
        offer.update(is_active=recurring, can_activate=not recurring, can_deactivate=recurring)
        services = data["billing"]["services"]["service"]
        services[:] = [x for x in services if x["id"] != change.service_id]
        if recurring:
            services.append({"id": change.service_id, "fullName": offer["name"], "is_blocked": False})
        save(db, number, data)
        db.execute("DELETE FROM actions WHERE id=?", (body.query_id,))
        return {"ok": True, "message": f"Услуга «{offer['name']}» {'подключена' if enabled else 'отключена'}."}

    @router.get("/phone", response_class=HTMLResponse)
    def phone():
        return '<meta charset=utf-8><h1>Тестовое SMS</h1><p>Код подтверждения <strong>123456</strong></p>'

    @router.post("/handoff")
    def handoff(number=Depends(owner)):
        return {"ticket_id": "DEMO-" + secrets.token_hex(4).upper()}

    def ticket(db, number, key):
        row = db.execute("SELECT value,status FROM actions WHERE id=? AND number=? AND kind='payment'",
                         (key, number)).fetchone()
        if not row:
            raise HTTPException(404, "Тестовый платёж не найден.")
        return row

    @router.post("/payment/link")
    def payment_link(body: Payment, number=Depends(owner), db=Depends(store)):
        limit = profile(db, number)["payment_limit"]
        if body.amount > Decimal(str(limit["left_rub"])):
            raise HTTPException(409, "Превышен лимит тестового пополнения.")
        key = secrets.token_hex(12)
        db.execute("INSERT INTO actions (id,number,kind,value) VALUES (?,?,'payment',?)",
                   (key, number, str(body.amount)))
        return {"payment_id": key, "url": "/pay/" + key, "amount_rub": float(body.amount), **limit}

    @router.get("/payment/{key}")
    def payment_status(key: str, number=Depends(owner), db=Depends(store)):
        return {"status": ticket(db, number, key)["status"]}

    @router.post("/pay/{key}")
    def pay(key: str, number=Depends(owner), db=Depends(store)):
        db.execute("BEGIN IMMEDIATE")
        row = ticket(db, number, key)
        if row["status"] == "paid":
            return {"status": "paid"}
        amount = Decimal(row["value"])
        data = profile(db, number)
        limit = data["payment_limit"]
        if amount > Decimal(str(limit["left_rub"])):
            raise HTTPException(409, "Превышен лимит тестового пополнения.")
        balance = data["billing"]["balance"][0]
        for obj, field, delta in ((limit, "left_rub", -amount), (limit, "topped_up_rub", amount),
                                  (balance, "sum", amount)):
            obj[field] = float(Decimal(str(obj[field])) + delta)
        data["billing"]["payment"].insert(0, {"type": "Пополнение", "sum": float(amount), "date": now().isoformat()})
        fee = Decimal(str(data["roaming"]["tariff"]["constructor"]["abon"]))
        if data["roaming"]["status_id"] == 3 and Decimal(str(balance["sum"])) > fee:
            debit(data, fee, "Абонентская плата")
            renew(data)
        save(db, number, data)
        db.execute("UPDATE actions SET status='paid' WHERE id=?", (key,))
        return {"status": "paid"}

    @router.get("/pay/{key}", response_class=HTMLResponse)
    def pay_page(key: str):
        return """<meta charset=utf-8><h1>Тестовое пополнение</h1>
            <p>Меняется только баланс демонстрационного номера.</p><button>Подтвердить</button><p id=result></p>
            <script>const token = new URLSearchParams(location.hash.slice(1)).get('token');
            history.replaceState(null, '', location.pathname);
            document.querySelector('button').onclick = async function () {
              this.disabled = true;
              try { const r = await fetch(location.pathname, {method:'POST', headers:{Authorization:'Bearer '+token}});
                document.querySelector('#result').textContent = r.ok ? 'Тестовый баланс пополнен.' : 'Платёж не прошёл.';
              } finally { this.disabled = false; }
            };</script>"""

    @router.post("/reset")
    def reset(number=Depends(owner), db=Depends(store)):
        db.execute("DELETE FROM profiles WHERE number=?", (number,))
        db.execute("DELETE FROM actions WHERE number=?", (number,))
        return {"ok": True}

    return router
