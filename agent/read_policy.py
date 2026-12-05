"""Map model classifications to server-owned read permissions for one chat turn."""
from dataclasses import dataclass
import re

if __package__:
    from .intent_classifier import Classification, Intent, Scope
    from .stand_reads import KnowledgeTopic
else:
    from intent_classifier import Classification, Intent, Scope
    from stand_reads import KnowledgeTopic


_PROFILE_INTENTS = {
    Intent.INTERNET_DOWN,
    Intent.TARIFF_INFO,
    Intent.NO_CONNECTION,
    Intent.DISPUTE_CHARGE,
    Intent.PAYMENT_MISSING,
    Intent.SLOW_INTERNET,
    Intent.CHARGE_DATE,
    Intent.PACKAGE_LIMIT,
    Intent.BALANCE,
}
_PHONE = re.compile(r"(?<!\d)(?:\+?[78][ \t().-]*)?(?:\d[ \t().-]*){9}\d(?!\d)")
_FOREIGN = re.compile(
    r"\bчуж(?:ой|ого|ом|ому|им|ая|ие|их|ую)\b"
    r"|\b(?:друг(?:ого|ому|ом)|чуж(?:ого|ому|ом))\s+"
    r"(?:абонент|пользовател|человек|номер|аккаунт)\w*"
    r"|\b(?:номер(?:а|е|у|ом)?|баланс|сч[её]т)\s+(?:мамы|папы|друга|подруги|брата|сестры)\b",
    re.IGNORECASE,
)
_TETHERING = re.compile(r"модем|разда", re.IGNORECASE)


def asks_for_external_subscriber(text: str) -> bool:
    # Without a verified owner number in this port, conservatively decline typed phone numbers.
    return bool(_PHONE.search(text) or _FOREIGN.search(text))


def mask_phone_numbers(text: str) -> str:
    return _PHONE.sub("[скрыто]", text)


@dataclass(frozen=True)
class ReadPlan:
    profile: bool = False
    knowledge: tuple[KnowledgeTopic, ...] = ()


def plan_reads(classification: Classification, message: str) -> ReadPlan:
    if classification.scope is not Scope.MOTIV:
        return ReadPlan()

    intents = classification.intents
    topics = []
    if Intent.DEVICE_SETTINGS in intents:
        topics.append(KnowledgeTopic.TETHERING if _TETHERING.search(message) else KnowledgeTopic.APN)
    if Intent.ROAMING in intents:
        topics.append(KnowledgeTopic.ROAMING)
    return ReadPlan(bool(_PROFILE_INTENTS.intersection(intents)), tuple(topics))
