"""Read-only contract for the two Swagger endpoints owned by the chat agent."""
from contextlib import asynccontextmanager
from enum import StrEnum
import os
import re
from urllib.parse import urlsplit

import httpx

if __package__:
    from .dialog_contracts import KnowledgeQuery
else:
    from dialog_contracts import KnowledgeQuery


class KnowledgeTopic(StrEnum):
    ROAMING = "роуминг"
    APN = "настройки точки доступа APN"
    TETHERING = "режим модема раздача мобильного интернета"
    WHITE_LIST = "белые списки ограничения мобильного интернета"
    SIM_COOLDOWN = "охлаждение SIM капча"


class StandProtocolError(RuntimeError):
    """The configured stand or its response does not match the chat contract."""


_BEARER = re.compile(r"Bearer ([A-Za-z0-9._~+/-]+={0,2})", re.IGNORECASE)

_KB_TOPICS = {
    "roaming": KnowledgeTopic.ROAMING.value,
    "apn": KnowledgeTopic.APN.value,
    "tethering": KnowledgeTopic.TETHERING.value,
    "white_list": KnowledgeTopic.WHITE_LIST.value,
    "sim_cooldown": KnowledgeTopic.SIM_COOLDOWN.value,
    "calls": "мобильные звонки",
    "device": "настройки телефона",
    "tariff": "тарифы Мотив",
}
_KB_ASPECTS = {
    "calls": "звонки", "internet": "интернет", "sms": "SMS",
    "tariff": "тариф", "balance": "баланс",
}
_KB_RESOURCES = {"rutube": "RuTube"}

# Exact names and common variants recognized by the chat. An unrecognized
# destination is a clarification, never a free-form search term.
_COUNTRY_FORMS = {
    "Абхазия": "Абхазию Абхазии Abkhazia",
    "Австралия": "Австралию Австралии Australia",
    "Австрия": "Австрию Австрии Austria",
    "Азербайджан": "Азербайджане Azerbaijan",
    "Армения": "Армению Армении Armenia",
    "Беларусь": "Беларуси Белоруссия Белоруссию Белоруссии Belarus",
    "Великобритания": "Великобританию Великобритании Англия Англию Англии UK",
    "Венгрия": "Венгрию Венгрии Hungary",
    "Вьетнам": "Вьетнаме Vietnam",
    "Германия": "Германию Германии Germany",
    "Греция": "Грецию Греции Greece",
    "Грузия": "Грузию Грузии Georgia",
    "Египет": "Египте Egypt",
    "Израиль": "Израиле Israel",
    "Индия": "Индию Индии India",
    "Индонезия": "Индонезию Индонезии Indonesia",
    "Испания": "Испанию Испании Spain",
    "Италия": "Италию Италии Italy",
    "Казахстан": "Казахстане Kazakhstan",
    "Катар": "Катаре Qatar",
    "Кипр": "Кипре Cyprus",
    "Кыргызстан": "Кыргызстане Киргизия Киргизии Киргизию Kyrgyzstan",
    "Китай": "Китае China",
    "Куба": "Кубу Кубе Cuba",
    "Мальдивы": "Мальдивах Maldives",
    "ОАЭ": "Эмираты UAE",
    "Россия": "Россию России РФ Russia",
    "Сербия": "Сербию Сербии Serbia",
    "США": "USA",
    "Таджикистан": "Таджикистане Tajikistan",
    "Таиланд": "Таиланде Тайланд Тайланде Thailand",
    "Тунис": "Тунисе Tunisia",
    "Турция": "Турцию Турции Турецкая_Республика Turkey Türkiye",
    "Узбекистан": "Узбекистане Uzbekistan",
    "Финляндия": "Финляндию Финляндии Finland",
    "Франция": "Францию Франции France",
    "Черногория": "Черногорию Черногории Montenegro",
    "Чехия": "Чехию Чехии Czechia",
    "Шри-Ланка": "Шри-Ланку Шри-Ланке Sri_Lanka",
    "Южная Корея": "Южную_Корею Южной_Корее South_Korea",
    "Япония": "Японию Японии Japan",
}
_COUNTRY_NAMES = {
    form.replace("_", " ").casefold(): name
    for name, variants in _COUNTRY_FORMS.items()
    for form in (name, *variants.split())
}
_COUNTRY_NAMES.update({
    "объединенные арабские эмираты": "ОАЭ",
    "объединённых арабских эмиратах": "ОАЭ",
    "united arab emirates": "ОАЭ",
    "united kingdom": "Великобритания",
    "united states": "США",
})
_COUNTRY_MENTION = re.compile(
    r"(?<![\w-])(?:" + "|".join(map(re.escape, sorted(_COUNTRY_NAMES, key=len, reverse=True))) + r")(?![\w-])",
)


def canonical_kb_country(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join(value.casefold().split())
    return _COUNTRY_NAMES.get(re.sub(r"^(?:в|во|на) ", "", name))


def kb_countries_in(text: str) -> set[str]:
    return {_COUNTRY_NAMES[match.group()] for match in _COUNTRY_MENTION.finditer(text.casefold())}


def is_bearer(header: str | None) -> bool:
    return bool(header and len(header) <= 8192 and _BEARER.fullmatch(header))


def _validate_base_url(url: str) -> str:
    parsed = urlsplit(url)
    local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname or not (parsed.scheme == "https" or local_http)
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
    ):
        raise StandProtocolError("STAND_URL must be an HTTPS origin or a local HTTP origin")
    return url.rstrip("/")


class StandReads:
    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def read_profile(self) -> dict:
        return self._object(await self._client.get("/profile"))

    async def search_kb(self, topic: KnowledgeTopic) -> list[dict]:
        if not isinstance(topic, KnowledgeTopic):
            raise TypeError("expected a supported knowledge topic")
        response = await self._client.get("/kb/search", params={"q": topic.value, "limit": 3})
        return self._articles(response, 3)

    async def search_evidence_kb(self, query: KnowledgeQuery) -> list[dict]:
        if not isinstance(query, KnowledgeQuery):
            raise TypeError("expected a KnowledgeQuery")
        query = KnowledgeQuery.model_validate(query.model_dump())
        country = canonical_kb_country(query.destination)
        if query.destination is not None and (query.topic != "roaming" or country is None):
            raise ValueError("unsupported country for knowledge search")
        origin = _validate_base_url(str(self._client.base_url))
        resource = _KB_RESOURCES.get(query.resource)
        if resource and query.topic != "white_list":
            raise ValueError("unsupported resource for this knowledge topic")
        terms = (_KB_TOPICS[query.topic], _KB_ASPECTS.get(query.aspect), country, resource)
        search = " ".join(term for term in terms if term)
        response = await self._client.get(
            f"{origin}/kb/search", params={"q": search, "limit": query.limit}, follow_redirects=False,
        )
        return self._articles(response, query.limit)

    @staticmethod
    def _articles(response: httpx.Response, limit: int) -> list[dict]:
        articles = StandReads._object(response).get("results")
        if not isinstance(articles, list) or not all(isinstance(item, dict) for item in articles):
            raise StandProtocolError("invalid knowledge search result")
        return articles[:limit]

    @staticmethod
    def _object(response: httpx.Response) -> dict:
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError:
            raise StandProtocolError("invalid response JSON") from None
        if not isinstance(data, dict):
            raise StandProtocolError("invalid response object")
        return data


@asynccontextmanager
async def open_stand_reads(base_url: str, bearer: str, *, verify: bool | str | None = None):
    if not is_bearer(bearer):
        raise StandProtocolError("invalid subscriber authorization")
    if verify is None:
        verify = os.getenv("STAND_VERIFY", "").strip() or True
    async with httpx.AsyncClient(
        base_url=_validate_base_url(base_url),
        headers={"Authorization": bearer},
        timeout=5.0,
        follow_redirects=False,
        trust_env=False,
        verify=verify,
    ) as client:
        yield StandReads(client)
