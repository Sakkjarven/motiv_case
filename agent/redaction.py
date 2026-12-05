"""Shared redaction of messages and optional feedback comments."""
import re

_AUTH_RE = re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+")
_CREDENTIAL_RE = re.compile(
    r'''(?i)\b((?:access_token|refresh_token|client_secret|llm_api_key|password|token|пароль)["']?\s*[:=]\s*["']?)[^&#\s"',}]+'''
)
_BARE_SECRET_RE = re.compile(r"\b(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|sk-[\w-]{12,})\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:(?:\+?7|8)[ ()-]*(?:\d[ ()-]*){10}|\d{10,})(?!\d)")
_CODE_CONTEXT_RE = re.compile(r"(?i)\b(?:код|sms|смс|otp)\b")
_SHORT_NUMBER_RE = re.compile(r"(?<!\d)(?<!\d[ -])(?:\d[ -]?){3,7}\d(?![ -]?\d)")
_EMAIL_RE = re.compile(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b")
_NAMED_PERSON_RE = re.compile(
    r'''(?i)(\b(?:фио|full_name|owner_name|меня зовут)["']?\s*[:=]?\s*["']?)([^\n\r,;.!?"}]+)'''
)
_FULL_NAME_RE = re.compile(r"\b[А-ЯЁ][а-яё]+(?:ов|ев|ин|ова|ева|ина)?\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:вич|вна)\b")
_URL_RE = re.compile(r"(?i)(?:https?://|www\.)[^\s<>]+")


def sanitize_replika(content: str) -> str:
    """Маскирует секреты, коды и номера перед сохранением реплики."""
    text = _AUTH_RE.sub(r"\1[скрыто]", content)
    text = _CREDENTIAL_RE.sub(r"\1[скрыто]", text)
    text = _BARE_SECRET_RE.sub("[скрыто]", text)
    text = _PHONE_RE.sub("[скрыто]", text)
    text = _EMAIL_RE.sub("[скрыто]", text)
    text = _NAMED_PERSON_RE.sub(r"\1[скрыто]", text)
    text = _FULL_NAME_RE.sub("[скрыто]", text)
    if _CODE_CONTEXT_RE.search(text) or _SHORT_NUMBER_RE.fullmatch(text.strip()):
        text = _SHORT_NUMBER_RE.sub("[скрыто]", text)
    return text.strip()


def sanitize_context_text(content: str, limit: int) -> str:
    """Model projection: redact before truncation; omit links entirely.

    Structured context is an allowlisted projection, never a raw profile. This
    is defense in depth for accidental identifiers in labels or user messages.
    """
    text = sanitize_replika(_URL_RE.sub("[ссылка скрыта]", content))
    return text[:limit].strip()


