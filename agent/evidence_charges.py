"""Read-only evidence from the subscriber's billing detail."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any

if __package__:
    from .chat_scenarios import card
    from .dialog_contracts import Check, EvidenceBundle, Fact, TopicRequest, TurnContext
    from .domain.billing import extract_billing, format_money, kopecks
    from .redaction import sanitize_replika
else:
    from chat_scenarios import card
    from dialog_contracts import Check, EvidenceBundle, Fact, TopicRequest, TurnContext
    from domain.billing import extract_billing, format_money, kopecks
    from redaction import sanitize_replika


# Stand timestamps without an offset are MOTIV local wall times. The profile
# has a home region but no separate subscriber timezone field.
_BILLING_TZ = timezone(timedelta(hours=5))
_EXPENSE_TYPES = {"fee": "Начисление", "call": "Звонок", "sms": "SMS"}
_CREDIT_TYPES = {"payment", "topup", "top_up", "credit", "refund"}
_NON_POSTED = {"pending", "failed", "cancelled", "canceled"}
_OPERATION_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)
_OPERATION_REF = re.compile(r"charge\.[0-9a-f]{24}")
_UNSAFE_LABEL = re.compile(
    r"[<>{}]|://|\[[^\]]+\]\(|(?<![\w.])(?:[a-z0-9-]+\.)+(?:[a-z]{2,24}|рф)(?!\w)", re.I,
)
_DAY_LIMIT = 3


@dataclass(frozen=True)
class _Charge:
    ref: str
    stamp: datetime
    position: int
    amount: int
    label: str
    deactivate_id: int | None
    service_id: int | None


def _stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not _OPERATION_TIMESTAMP.fullmatch(value):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.replace(tzinfo=_BILLING_TZ) if stamp.tzinfo is None else stamp.astimezone(_BILLING_TZ)
    except (ValueError, OverflowError):
        return None


def _name(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 100 or not value.isprintable() or _UNSAFE_LABEL.search(value):
        return ""
    safe = sanitize_replika(value)
    return "" if "[скрыто]" in safe else safe


def _token(value: Any) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def _stand_id(row: Mapping[str, Any]) -> str | None:
    value = row.get("id")
    if type(value) is int or isinstance(value, str) and 0 < len(value) <= 100:
        return f"id:{value}"
    return None


def _read_charges(
    profile: Mapping[str, Any], details: Mapping[str, Any], operations: list, now: datetime,
) -> tuple[list[_Charge], list[tuple[datetime | None, int, int | None]]]:
    raw_categories = details.get("categories")
    categories = {
        row["id"]: _name(row.get("name")) for row in raw_categories
        if isinstance(row, Mapping) and type(row.get("id")) is int
    } if isinstance(raw_categories, list) else {}
    offers = {offer.service_id: offer for offer in extract_billing(profile).offers}
    stand_ids = Counter(_stand_id(row) for row in operations if isinstance(row, Mapping))
    occurrences = Counter()
    charges = []
    uncertain = []
    if details.get("complete") is False or details.get("has_more") is True:
        uncertain.append((None, -1, None))
    for position, row in enumerate(operations):
        if not isinstance(row, Mapping):
            uncertain.append((None, position, None))
            continue
        kind = _token(row.get("type"))
        direction = _token(row.get("direction"))
        service_id = row.get("service_id") if type(row.get("service_id")) is int else None
        amount = kopecks(row.get("price"))
        # In the stand, posted fee, call and SMS expenses have positive costs.
        # A paid incoming call in roaming can still be a debit.
        if (kind in _CREDIT_TYPES or direction == "credit" or _token(row.get("status")) in _NON_POSTED
                or (amount is not None and amount <= 0)):
            continue
        stamp = _stamp(row.get("date"))
        if stamp is not None and stamp > now:
            continue
        if stamp is None or amount is None or (kind not in _EXPENSE_TYPES and direction != "debit"):
            uncertain.append((stamp, position, service_id))
            continue

        offer = offers.get(service_id)
        category_id = row.get("category_id")
        label = _EXPENSE_TYPES.get(kind, "Списание")
        if kind == "fee" and type(category_id) is int:
            label = categories.get(category_id, "").capitalize() or label
        row_name = _name(row.get("name"))
        name = row_name or (_name(offer.name) if offer else "")
        if name:
            label = f"{label}: {name}"
        elif label in {"Списание", "Начисление"}:
            label += " (назначение не указано)"
        identity = _stand_id(row)
        if identity is None or stand_ids[identity] != 1:
            row_key = (stamp.isoformat(), kind, amount, row_name,
                       service_id if type(service_id) is int else None,
                       category_id if type(category_id) is int else None)
            occurrences[row_key] += 1
            identity = f"row:{row_key!r}:{occurrences[row_key]}"
        ref = "charge." + sha256(identity.encode(errors="backslashreplace")).hexdigest()[:24]
        deactivate_id = None
        if offer and offer.service_id <= 2**53 - 1 and offer.is_active and offer.can_deactivate:
            deactivate_id = offer.service_id
        charges.append(_Charge(ref, stamp, position, amount, label, deactivate_id, service_id))
    # Python's stable sort keeps the source row order for equal timestamps.
    charges.sort(key=lambda charge: charge.stamp, reverse=True)
    return charges, uncertain


def _add_charge(bundle: EvidenceBundle, charge: _Charge, index: int, now: datetime) -> None:
    fields = (
        (f"charge_date_{index}", "date", "Дата и время списания", charge.stamp.strftime("%d.%m.%Y %H:%M")),
        (f"charge_label_{index}", "charge_label", "Назначение списания", charge.label),
        (f"charge_amount_{index}", "charge_amount", "Сумма списания", format_money(charge.amount)),
    )
    bundle.facts.extend(Fact(id=fact_id, kind=kind, label=label, display_value=value,
                             source="profile", as_of=now, subject_ref=charge.ref)
                        for fact_id, kind, label, value in fields)
    buttons = None
    if charge.deactivate_id is not None:
        buttons = [{"kind": "service", "label": "Отключить услугу",
                    "service_id": charge.deactivate_id, "action": "deactivate"}]
    bundle.events.append(card("Платное списание", [{"label": label, "value": value}
                                                   for _, _, label, value in fields], buttons))


def collect_charge_evidence(
    profile: Mapping[str, Any] | None, requests: Sequence[TopicRequest], now: datetime,
    context: TurnContext | None = None,
) -> EvidenceBundle:
    if not requests:
        return EvidenceBundle()
    if profile is None:
        return EvidenceBundle(missing=["charge_detail_unavailable"])

    local_now = now.astimezone(_BILLING_TZ)
    details = profile.get("detalization")
    operations = details.get("operations") if isinstance(details, Mapping) else None
    available = isinstance(operations, list)
    charges, uncertain = _read_charges(profile, details, operations, local_now) if available else ([], [])
    selectors = {}
    for request in requests:
        day, ordinal = request.slots.day, request.slots.charge_ordinal
        ref = request.refers_to
        ref = ref if not day and not ordinal and ref and _OPERATION_REF.fullmatch(ref) else None
        paid = request.slots.charge_scope == "paid_subscriptions"
        prior = _prior_subscription_ids(context, request) if paid else frozenset()
        selectors[(day, ordinal or (None if day or ref else "last"), ref, paid, prior)] = None
    bundle = EvidenceBundle()
    shown: set[int] = set()
    reported_days: set[str] = set()
    for day, ordinal, ref, paid, prior in selectors:
        suffix = "_".join(part for part in (day, ordinal, ref, "subscriptions" if paid else None) if part)
        target = local_now.date() - timedelta(days=int(day == "yesterday")) if day else None
        period = f" за {target:%d.%m.%Y}" if target else ""
        category = "Списания за платные подписки" if paid else "Платные списания"
        paid_ids = None
        catalog_incomplete = False
        if paid:
            offers = extract_billing(profile).offers
            paid_ids = prior or {offer.service_id for offer in offers if offer.is_active and offer.is_paid_subscription}
            raw_offers = profile.get("available_services")
            catalog_incomplete = not prior and (not isinstance(raw_offers, list) or len(offers) != len(raw_offers))
            if catalog_incomplete and "paid_subscription_catalog_incomplete" not in bundle.missing:
                bundle.missing.append("paid_subscription_catalog_incomplete")
        if target and day not in reported_days:
            bundle.facts.append(Fact(id=f"charge_period_{day}", kind="date", label="Проверяемая дата списаний",
                                     display_value=f"{target:%d.%m.%Y}", source="regulation", as_of=now,
                                     subject_ref=f"charge_period.{day}"))
            reported_days.add(day)

        selection = [(index, charge) for index, charge in enumerate(charges, 1)
                     if (paid_ids is None or charge.service_id in paid_ids)
                     and (target is None or charge.stamp.date() == target)]
        incomplete = [(stamp, position) for stamp, position, service_id in uncertain
                      if (paid_ids is None or service_id is None or service_id in paid_ids)
                      and (stamp is None or target is None or stamp.date() == target)]
        if ref:
            selection = [(index, charge) for index, charge in selection if charge.ref == ref]
        elif ordinal:
            index = 1 if ordinal == "previous" else 0
            selection = selection[index:index + 1]
            if incomplete and selection:
                _, charge = selection[0]
                if any(stamp is None or (stamp, -position) >= (charge.stamp, -charge.position)
                       for stamp, position in incomplete):
                    selection = []
        elif len(selection) > _DAY_LIMIT:
            count = len(selection)
            shown_status = f"Показаны {_DAY_LIMIT} из {count} подтверждённых списаний."
            bundle.facts.append(Fact(id=f"charge_shown_{suffix}", kind="status", label="Объём выборки списаний",
                                     display_value=shown_status, source="profile", as_of=now,
                                     subject_ref=f"charge_period.{day}"))
            bundle.events.append(card(f"{category}{period}", [
                {"label": "Подтверждено", "value": str(count)}, {"label": "Показано", "value": str(_DAY_LIMIT)},
            ]))
            selection = selection[:_DAY_LIMIT]

        status = None
        missing = None
        if not available:
            missing = "charge_detail_unavailable"
            status = f"Детализация недоступна. Проверить списания{period} не удалось."
        elif ref and not selection:
            missing = "charge_reference_unavailable"
            status = "Запрошенное списание не удалось подтвердить в актуальной детализации."
        elif incomplete:
            missing = "charge_detail_incomplete"
            status = f"Детализация{period} неполная."
            if not selection:
                target_label = {"last": "последнее списание", "previous": "предпоследнее списание"}.get(ordinal)
                status += f" Не удалось подтвердить {target_label}." if target_label else " Проверить, были ли списания, не удалось."
        elif catalog_incomplete:
            status = "Каталог подписок неполон. Учитываются только подтверждённые платные подписки."
        elif not selection and paid:
            status = f"В доступной детализации нет списаний за выбранные платные подписки{period}."
        elif not selection and ordinal == "previous":
            missing = "charge_previous_unavailable"
            status = f"В доступной детализации{period} нет предпоследнего платного списания."
        elif not selection:
            status = f"В доступной детализации нет платных списаний{period}."
        if missing and missing not in bundle.missing:
            bundle.missing.append(missing)
        if status:
            bundle.facts.append(Fact(id=f"charge_status_{suffix}", kind="status", label="Результат проверки списаний",
                                     display_value=status, source="profile", as_of=now,
                                     subject_ref=ref or (f"charge_period.{day}" if day else f"charge_query.{suffix}")))
        check = Check(label=f"{category}{period}", result=status or "Подтверждены операции по запросу.",
                      source="profile")
        if check not in bundle.checks:
            bundle.checks.append(check)

        for index, charge in selection:
            if index not in shown:
                _add_charge(bundle, charge, index, now)
                shown.add(index)
    return bundle


def _prior_subscription_ids(context: TurnContext | None, request: TopicRequest) -> frozenset[int]:
    if not context or not any(
        focus and focus.id == request.refers_to and focus.slots.service_view == "paid_subscriptions"
        for focus in (context.focus, *context.related)
    ):
        return frozenset()
    return frozenset(int(match[1]) for fact in context.fact_refs if fact.source == "profile"
                     and (match := re.fullmatch(r"paid_subscription_([0-9]{1,16})", fact.id))
                     and fact.subject_ref == f"service_{match[1]}")
