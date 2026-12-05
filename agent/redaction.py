"""Shared redaction of messages and optional feedback comments."""
import re

_AUTH_RE = re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+")
_CREDENTIAL_RE = re.compile(
    r"(?i)\b((?:access_token|refresh_token|client_secret|llm_api_key|password|token|пароль)\s*[:=]\s*)[^&#\s]+"
)
_BARE_SECRET_RE = re.compile(r"\b(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|sk-[\w-]{12,})\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:(?:\+?7|8)[ ()-]*(?:\d[ ()-]*){10}|\d{10,})(?!\d)")
_CODE_CONTEXT_RE = re.compile(r"(?i)\b(?:код|sms|смс|otp)\b")
_SHORT_NUMBER_RE = re.compile(r"(?<!\d)(?<!\d[ -])(?:\d[ -]?){3,7}\d(?![ -]?\d)")


def sanitize_replika(content: str) -> str:
    """Маскирует секреты, коды и номера перед сохранением реплики."""
    text = _AUTH_RE.sub(r"\1[скрыто]", content)
    text = _CREDENTIAL_RE.sub(r"\1[скрыто]", text)
    text = _BARE_SECRET_RE.sub("[скрыто]", text)
    text = _PHONE_RE.sub("[скрыто]", text)
    if _CODE_CONTEXT_RE.search(text) or _SHORT_NUMBER_RE.fullmatch(text.strip()):
        text = _SHORT_NUMBER_RE.sub("[скрыто]", text)
    return text.strip()


