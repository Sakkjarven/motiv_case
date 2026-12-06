"""Ordered internet diagnosis. Results are proposals, never executed actions."""
from dataclasses import dataclass
from enum import IntEnum

from .billing import BillingFacts, ServiceOffer


class InternetCause(IntEnum):
    REGIONAL_RESTRICTION = 1
    SIM_COOLDOWN = 2
    SUBSCRIPTION_UNPAID = 3
    PACK_EXHAUSTED = 4
    NEGATIVE_BALANCE = 5
    MOBILE_INTERNET_MISSING = 6
    ACCESSIBLE_INTERNET = 7
    CHECK_APN = 8


@dataclass(frozen=True)
class ServiceProposal:
    offer: ServiceOffer
    action: str


@dataclass(frozen=True)
class Diagnosis:
    cause: InternetCause | None
    missing: tuple[str, ...] = ()
    calculated_topup_kopecks: int | None = None
    payable_topup_kopecks: int | None = None
    payment_blocker: str | None = None
    services: tuple[ServiceProposal, ...] = ()


def subscription_topup(subscription_kopecks: int, balance_kopecks: int) -> int:
    """Case formula: subscription - balance + one kopeck; no rounding."""
    for value in (subscription_kopecks, balance_kopecks):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("Money must be integer kopecks")
    if subscription_kopecks < 0:
        raise ValueError("Subscription cannot be negative")
    return subscription_kopecks - balance_kopecks + 1


def negative_balance_topup(balance_kopecks: int) -> int:
    if isinstance(balance_kopecks, bool) or not isinstance(balance_kopecks, int):
        raise TypeError("Money must be integer kopecks")
    if balance_kopecks >= 0:
        raise ValueError("Expected negative balance")
    return -balance_kopecks + 1000


def _topup(cause: InternetCause, amount: int, facts: BillingFacts) -> Diagnosis:
    # The API minimum is 1 RUB. Preserve the case formula for explanation,
    # separately expose the smallest legal payment. Never cap to the limit:
    # that could leave the subscriber short of the required amount.
    if amount <= 0:
        return Diagnosis(cause, calculated_topup_kopecks=amount,
                         payment_blocker="inconsistent_billing")
    payable = max(100, amount)
    if facts.payment_left_kopecks is None:
        return Diagnosis(cause, calculated_topup_kopecks=amount,
                         payment_blocker="payment_limit_unknown")
    if payable > facts.payment_left_kopecks:
        return Diagnosis(cause, calculated_topup_kopecks=amount,
                         payment_blocker="payment_limit_exceeded")
    return Diagnosis(cause, calculated_topup_kopecks=amount,
                     payable_topup_kopecks=payable)


def _subscription_payment(facts: BillingFacts) -> Diagnosis:
    cause = InternetCause.SUBSCRIPTION_UNPAID
    missing = tuple(key for key in ("subscription_kopecks", "balance_kopecks") if getattr(facts, key) is None)
    if missing:
        return Diagnosis(cause, missing)
    return _topup(cause, subscription_topup(facts.subscription_kopecks, facts.balance_kopecks), facts)


def calculate_topup(facts: BillingFacts) -> Diagnosis:
    """Calculate an explicit payment request from billing, independent of device checks."""
    if facts.subscription_unpaid is True:
        return _subscription_payment(facts)
    if facts.subscription_unpaid is None:
        return Diagnosis(None, ("subscription_unpaid",))
    if facts.balance_kopecks is None:
        return Diagnosis(None, ("balance_kopecks",))
    if facts.balance_kopecks < 0:
        return _topup(InternetCause.NEGATIVE_BALANCE, negative_balance_topup(facts.balance_kopecks), facts)
    return Diagnosis(None)


def _proposal(facts: BillingFacts, service_id: int, action: str) -> tuple[ServiceProposal, ...]:
    for offer in facts.offers:
        if offer.service_id != service_id:
            continue
        if action == "activate" and not offer.is_active and offer.can_activate:
            if facts.active_service_ids is None or service_id in facts.active_service_ids:
                continue
            if facts.balance_kopecks is not None and facts.balance_kopecks >= offer.price_kopecks:
                return (ServiceProposal(offer, action),)
        if (action == "deactivate" and offer.is_active and offer.can_deactivate
                and facts.active_service_ids is not None and service_id in facts.active_service_ids):
            return (ServiceProposal(offer, action),)
    return ()


def diagnose_internet(facts: BillingFacts) -> Diagnosis:
    """Stop on the first cause or an unknown earlier prerequisite.

    CHECK_APN means billing checks passed, not that internet works. URLs and
    APN instructions must be supplied separately from approved sources.
    """
    C = InternetCause
    if facts.regional_restriction is None:
        return Diagnosis(None, ("regional_restriction",))
    if facts.regional_restriction:
        return Diagnosis(C.REGIONAL_RESTRICTION)
    observed = facts.active_service_ids if facts.active_service_ids is not None else facts.partial_active_service_ids
    if observed & {2207, 2208}:
        return Diagnosis(C.SIM_COOLDOWN)
    if facts.active_service_ids is None:
        return Diagnosis(None, ("active_service_ids",))
    if facts.internet_gb is None:
        return Diagnosis(None, ("internet_gb",))
    if facts.internet_gb == 0:
        if facts.subscription_unpaid is None:
            return Diagnosis(None, ("subscription_unpaid",))
        if facts.subscription_unpaid:
            return _subscription_payment(facts)
        proposals = _proposal(facts, 1740, "activate") + _proposal(facts, 1249, "activate")
        return Diagnosis(C.PACK_EXHAUSTED, services=proposals)
    if facts.balance_kopecks is None:
        return Diagnosis(None, ("balance_kopecks",))
    if facts.balance_kopecks < 0:
        return _topup(C.NEGATIVE_BALANCE, negative_balance_topup(facts.balance_kopecks), facts)
    if 1244 not in facts.active_service_ids:
        return Diagnosis(C.MOBILE_INTERNET_MISSING, services=_proposal(facts, 1244, "activate"))
    if 2027 in facts.active_service_ids:
        return Diagnosis(C.ACCESSIBLE_INTERNET, services=_proposal(facts, 2027, "deactivate"))
    return Diagnosis(C.CHECK_APN)
