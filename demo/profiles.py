"""Map the public login menu to the regression suite's synthetic subscribers."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eval.acceptance import PROFILES

FIXTURES = Path(__file__).resolve().parents[1] / "agent/tests/fixtures"
KINDS = ("restriction", "cooldown", "unpaid", "exhausted", "negative", "no_internet_service",
         "accessible", "ok", "negative", "cooldown", "ok")
NUMBERS = {f"90000000{index:02}": kind for index, kind in enumerate(KINDS, 1)}


def subscriber(number):
    profile = json.loads((FIXTURES / "profile_restriction.json").read_text(encoding="utf-8"))
    sample = PROFILES[NUMBERS[number]]()
    now = datetime.now(timezone(timedelta(hours=5)))
    billing = profile["billing"]
    profile["owner"]["msisdn"] = number
    profile["regional_restriction"] = sample["regional_restriction"]
    profile["roaming"]["status_id"] = sample["roaming"].get("status_id", 1)
    due = (now + timedelta(days=14)).date()
    profile["roaming"]["charge_date"] = due.isoformat()
    billing["tariff"]["tariffPlan"]["nextChargeDate"] = due.strftime("%d.%m.%Y")
    billing["balance"][0]["sum"] = float(sample["billing"]["balance"][0]["sum"])
    for row in billing["resourcePack"]:
        if row["unit_name"] == "Гб":
            row["volume"] = 0 if number.endswith("10") else float(sample["billing"]["resourcePack"][0]["volume"])
    services = billing["services"]["service"]
    active = {row["id"] for row in sample["billing"]["services"]["service"]}
    if number.endswith("09"):
        active.discard(1244)
    if number.endswith("11"):
        active.update((2101, 2102))
    services[:] = [row for row in services if row["id"] != 1244 or 1244 in active]
    names = {offer["id"]: offer["name"] for offer in profile["available_services"]}
    for sid in sorted(active - {row["id"] for row in services}):
        services.append({"id": sid, "fullName": names.get(sid, "Период охлаждения SIM"), "is_blocked": False})
    active.update(row["id"] for row in services)
    for offer in profile["available_services"]:
        on = offer["id"] in active
        offer.update(is_active=on, can_activate=not on, can_deactivate=on)
    if number.endswith("11"):
        for days, sid, price in ((1, 2101, 3), (2, 2102, 15)):
            profile["detalization"]["operations"].append(
                dict(type="fee", name=names[sid], service_id=sid, price=price,
                     date=(now - timedelta(days=days)).strftime("%Y-%m-%dT03:00:00")))
    return profile
