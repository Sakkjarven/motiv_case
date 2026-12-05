"""Extract facts from the documented stand profile without inventing defaults.

Money is stored in integer kopecks. None means unavailable or invalid, never zero.
The stand adapter can call extract_billing() after authenticating the subscriber.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import re
from typing import Any, Mapping


BILLING_TZ = timezone(timedelta(hours=5))
BILLING_MONTHS = (
    "январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)


def billing_month(month: int | str, year: int | None, now: datetime, *, upcoming: bool = False) -> tuple[int, int]:
    local = now.astimezone(BILLING_TZ)
    if month == "current":
        return local.year, local.month
    if year is None:
        year = local.year + int(month < local.month) if upcoming else local.year - int(month > local.month)
    return year, month


def decimal_value(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def kopecks(value: Any) -> int | None:
    """Reject fractional kopecks instead of silently rounding billing data."""
    result = decimal_value(value)
    if result is None:
        return None
    # Inspect decimal digits directly: context-based multiplication can
    # underflow a tiny nonzero number to zero and accidentally accept it.
    if result.is_zero():
        return 0
    sign, digits, exponent = result.as_tuple()
    exponent += 2
    if exponent < 0:
        if -exponent >= len(digits) or any(digits[exponent:]):
            return None
        digits = digits[:exponent]
        exponent = 0
    if len(digits) + exponent > 16:
        return None
    amount = 0
    for digit in digits:
        amount = amount * 10 + digit
    amount *= 10**exponent
    if amount > 10**15:
        return None
    return -amount if sign else amount


def _sum_volumes(values: list[Decimal | None]) -> Decimal | None:
    if not values or any(v is None or v < 0 for v in values):
        return None
    # Bound representation size, not the subscriber's tariff. Never silently
    # round a positive pack to zero or let an extreme exponent crash diagnosis.
    nonzero = [v for v in values if not v.is_zero()]
    if not nonzero:
        return Decimal(0)
    if any(v.adjusted() > 1000 or v.as_tuple().exponent < -1000 for v in nonzero):
        return None
    precision = max(v.adjusted() for v in nonzero) - min(v.as_tuple().exponent for v in nonzero)
    with localcontext() as ctx:
        ctx.prec = max(28, precision + len(str(len(nonzero))) + 2)
        return sum(nonzero, Decimal(0))


def remaining_volume(packs: Any, requested_unit: str) -> Decimal | None:
    """Sum a complete set of pack balances for a documented unit."""
    if not isinstance(packs, list):
        return None
    volumes = []
    for row in packs:
        unit = _mapping(row).get("unit_name")
        if not isinstance(unit, str):
            return None
        unit = unit.strip().casefold()
        if unit == requested_unit:
            volumes.append(decimal_value(row.get("volume")))
        elif unit not in {"гб", "мин", "sms"}:
            # An unfamiliar pack may contain the requested resource.
            return None
    return _sum_volumes(volumes)


def format_money(amount: int) -> str:
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise TypeError("Money must be integer kopecks")
    sign = "−" if amount < 0 else ""
    rub, kop = divmod(abs(amount), 100)
    return f"{sign}{rub},{kop:02d} ₽"


def _mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _id(value: Any) -> int | None:
    # Service IDs are identifiers, not rounded numeric values.
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


@dataclass(frozen=True)
class ServiceOffer:
    service_id: int
    name: str
    price_kopecks: int
    period: str
    conditions: str
    is_active: bool
    can_activate: bool
    can_deactivate: bool

    @property
    def is_paid_subscription(self) -> bool:
        return self.price_kopecks > 0 and bool(re.search(
            r"\b(?:сутки|суток|день|дней|недел\w*|месяц\w*|год\w*|ежедневно|еженедельно|ежемесячно|ежегодно)\b",
            self.period.casefold(),
        ))


@dataclass(frozen=True)
class BillingFacts:
    balance_kopecks: int | None
    internet_gb: Decimal | None
    subscription_kopecks: int | None
    subscription_unpaid: bool | None
    regional_restriction: bool | None
    active_service_ids: frozenset[int] | None
    offers: tuple[ServiceOffer, ...]
    payment_left_kopecks: int | None
    # When a list is incomplete, observed IDs still prove presence, never absence.
    partial_active_service_ids: frozenset[int] = frozenset()


def extract_billing(profile: Mapping) -> BillingFacts:
    """Normalize only documented fields; no subscriber selection or side effects.

    Balances and GB packs are additive. Both service collections are inspected.
    A missing GB pack is unknown. A missing status_id inside a valid roaming
    object means normal charging, as documented by the stand.
    """
    billing = _mapping(profile.get("billing"))
    roaming_raw = profile.get("roaming")
    roaming = _mapping(roaming_raw)
    balances = billing.get("balance")
    balance = None
    if isinstance(balances, list) and balances:
        amounts = [kopecks(_mapping(row).get("sum")) for row in balances]
        if all(x is not None for x in amounts):
            balance = sum(amounts)

    gb = remaining_volume(billing.get("resourcePack"), "гб")

    services = _mapping(billing.get("services"))
    active = set()
    complete = True
    for key in ("service", "ownTariffService"):
        rows = services.get(key)
        if not isinstance(rows, list):
            complete = False
            continue
        for raw in rows:
            row = _mapping(raw)
            sid = _id(row.get("id"))
            if sid is None or not isinstance(row.get("is_blocked"), bool):
                complete = False
            elif not row["is_blocked"]:
                active.add(sid)

    status = roaming.get("status_id")
    unpaid = None
    if isinstance(roaming_raw, Mapping):
        if "status_id" not in roaming:
            unpaid = False
        elif isinstance(status, int) and not isinstance(status, bool):
            unpaid = status == 3

    abon = kopecks(_mapping(_mapping(roaming.get("tariff")).get("constructor")).get("abon"))
    if abon is not None and abon < 0:
        abon = None

    offers = []
    seen = set()
    duplicates = set()
    raw_offers = profile.get("available_services")
    for raw in raw_offers if isinstance(raw_offers, list) else []:
        row = _mapping(raw)
        sid = _id(row.get("id"))
        if sid in seen:
            duplicates.add(sid)
        seen.add(sid)
        price = kopecks(row.get("price_rub"))
        if sid is None or price is None or price < 0:
            continue
        if not all(isinstance(row.get(k), bool) for k in
                   ("is_active", "can_activate", "can_deactivate")):
            continue
        if not all(isinstance(row.get(k), str) and row[k].strip()
                   for k in ("name", "period", "conditions")):
            continue
        offers.append(ServiceOffer(sid, row["name"], price, row["period"],
                                   row["conditions"], row["is_active"],
                                   row["can_activate"], row["can_deactivate"]))

    left = kopecks(_mapping(profile.get("payment_limit")).get("left_rub"))
    if left is not None and not 0 <= left <= 1_500_000:
        left = None
    regional = profile.get("regional_restriction")
    return BillingFacts(balance, gb, abon, unpaid,
                        regional if isinstance(regional, bool) else None,
                        frozenset(active) if complete else None,
                        tuple(o for o in offers if o.service_id not in duplicates), left,
                        partial_active_service_ids=frozenset() if complete else frozenset(active))
