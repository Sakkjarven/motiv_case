"""Recognize explicit subscriber requests shared by both chat routes."""

import re
from datetime import date


SERVICE_LIST = re.compile(
    r"\b(?:какие\b.{0,30}\bуслуг\w*|(?:мои|подключенн\w*|активн\w*)\s+услуг\w*|"
    r"список\s+(?:моих\s+)?услуг\w*|провер\w*\s+платн\w*\s+подписк\w*)\b"
)
ADD_DATA = re.compile(r"\b(?:добав\w*|докуп\w*)\s+(?:мне\s+)?(?:в\s+)?(?:мобильн\w*\s+)?(?:интернет\w*|инет)\b")
SERVICE_ACTION = re.compile(r"\b(?:подключ\w*|отключ\w*|добав\w*|докуп\w*|убер\w*)\b")
DATA_SIZE = re.compile(r"\b\d{1,3}\s*(?:гб|гигабайт\w*)\b")
CHARGE_SELECTORS = {
    "day": {"today": r"\bсегодня\b", "yesterday": r"\bвчера\w*\b"},
    "charge_ordinal": {"last": r"\bпоследн\w*\b", "previous": r"\bпредпоследн\w*\b"},
}
TRAVEL_PLAN = re.compile(
    r"\b(?:планиру\w*\s+(?:поезд\w*|путешеств\w*)|поездк\w*|путешеств\w*|"
    r"еду|едем|лечу|летим|за\s+границ\w*)\b"
)
TRAVEL = re.compile(TRAVEL_PLAN.pattern + r"|\bроуминг\w*\b")
CALL_PRICE = re.compile(r"\b(?:звон\w*|вызов\w*)\b")
REFUND = re.compile(r"\b(?:верн\w*|возврат\w*).{0,55}\b(?:деньг\w*|платеж\w*)\b")
TRANSFER = re.compile(r"\bперен(?:ести|ос\w*) номера?\b")
REFUND_EXPLANATION = (
    "Возврат платежа проверяет оператор. Он уточнит данные платежа и скажет, возможен ли возврат. "
    "Передать обращение?"
)
CHARGE_REFERENCE_PATTERN = r"charge\.[a-p]{24}"
CHARGE_REF = re.compile(r"разобрать списание (" + CHARGE_REFERENCE_PATTERN + r")")
ACTIVE_MONTH = re.compile(r"\b(?:текущ\w*|этом|этот)\s+месяц\w*\b")
_MONTHS = (
    "январ", "феврал", "март", "апрел", "ма[йеяю]", "июн", "июл",
    "август", "сентябр", "октябр", "ноябр", "декабр",
)
_MONTH = re.compile(
    r"\b(?P<month>" + "|".join(f"(?:{part})" for part in _MONTHS)
    + r")\w*(?:\s+(?P<year>20\d{2})\b)?"
)


def normalized(text: str) -> str:
    return text.casefold().replace("ё", "е").strip()


def charge_month(text: str) -> str | None:
    if ACTIVE_MONTH.search(text):
        return "current"
    match = _MONTH.search(text)
    if not match:
        return None
    month = next(i for i, pattern in enumerate(_MONTHS, 1) if re.fullmatch(pattern, match["month"]))
    return f"{match['year']}-{month:02}" if match["year"] else f"{month:02}"


def month_for_period(selector: str, today: date) -> tuple[int, int]:
    if selector == "current":
        return today.year, today.month
    if "-" in selector:
        year, month = map(int, selector.split("-"))
        return year, month
    month = int(selector)
    return today.year - int(month > today.month), month


def charge_selectors(text: str) -> dict:
    text = normalized(text)
    return {
        **{field: next((value for value, pattern in options.items() if re.search(pattern, text)), None)
           for field, options in CHARGE_SELECTORS.items()},
        "charge_month": charge_month(text),
    }


def service_name(text: str) -> str | None:
    if match := re.search(r'[«“"]([^»”"]{1,80})[»”"]', text):
        return match[1].strip()
    if match := DATA_SIZE.search(text):
        return match[0]
    if ADD_DATA.search(text) or re.search(r"\bподключ\w*\s+(?:мне\s+)?пакет\s+интернета\b", text):
        return "пакет интернета"
    if re.search(r"\bроуминг\b", text):
        return "роуминг"
    if match := re.search(r"\b(?:услуг\w*|подписк\w*)\s+([\w -]{1,80})[?!.,]*$", text):
        return match[1].strip()
    return None
