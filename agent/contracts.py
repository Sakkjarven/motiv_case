"""Типы и порты слоя «Стенд и сессии» (ветка codex/stand-session).

См. docs/contracts/chat-v1.md, раздел «Стыки Python»:
  - ProfileReader.get_profile(access_token)      -> ProfileSnapshot
  - KnowledgeSearch.search(access_token, query, limit) -> список фрагментов
  - ConversationRepository (create/list/get/append), методы с ID сверяют владельца

Владельцем сигнатур портов является линия backend-chat; до её выхода эти
сигнатуры считаются локальной реализацией контракта и уточняются на H6.
"""
from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Стенд: /oauth/token
# ---------------------------------------------------------------------------

class StandTokens(BaseModel):
    """Ответ стенда /oauth/token (см. openapi TokenResponse)."""
    model_config = ConfigDict(extra="allow")
    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None


# ---------------------------------------------------------------------------
# Стенд: /profile — минимальный типизированный снимок
# ---------------------------------------------------------------------------

class Region(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int | None = None
    name: str | None = None


class Owner(BaseModel):
    """Владелец номера. msisdn — доверенный идентификатор владельца сессии."""
    model_config = ConfigDict(extra="allow")
    msisdn: str | None = None
    full_name: str | None = None
    region: Region | None = None


class TariffPlan(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int | None = None
    name: str | None = None
    lastChargeDate: str | None = None
    nextChargeDate: str | None = None


class Tariff(BaseModel):
    model_config = ConfigDict(extra="allow")
    tariffPlan: TariffPlan | None = None
    hasCodeword: bool | None = None


class BalanceItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    type_id: int | None = None
    type_name: str | None = None
    sum: float | None = None


class ResourcePack(BaseModel):
    model_config = ConfigDict(extra="allow")
    balanceId: int | None = None
    volume: float | None = None
    nominal: float | None = None
    unit_id: int | None = None
    unit_name: str | None = None
    isServMain: bool | None = None


class StandService(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int | None = None
    fullName: str | None = None
    startDate: str | None = None
    is_blocked: bool | None = None


class BillingServices(BaseModel):
    model_config = ConfigDict(extra="allow")
    service: list[StandService] = Field(default_factory=list)
    ownTariffService: list[StandService] = Field(default_factory=list)


class Billing(BaseModel):
    model_config = ConfigDict(extra="allow")
    tariff: Tariff | None = None
    balance: list[BalanceItem] = Field(default_factory=list)
    payment: list[dict] = Field(default_factory=list)
    resourcePack: list[ResourcePack] = Field(default_factory=list)
    services: BillingServices | None = None


class Roaming(BaseModel):
    model_config = ConfigDict(extra="allow")
    roaming_type: str | None = None
    status_id: int | None = None  # 3 — абонплата не списана
    charge_date: str | None = None
    tariff: dict | None = None  # внутри constructor.abon — абонплата строкой


class AvailableService(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int | None = None
    name: str | None = None
    price_rub: float | None = None
    period: str | None = None
    conditions: str | None = None
    is_active: bool | None = None
    can_activate: bool | None = None
    can_deactivate: bool | None = None


class PaymentLimit(BaseModel):
    model_config = ConfigDict(extra="allow")
    limit_rub: float | None = None
    topped_up_rub: float | None = None
    left_rub: float | None = None


class ProfileSnapshot(BaseModel):
    """Минимальный типизированный снимок /profile.

    Неизвестные и отсутствующие поля — None/пустые коллекции, но не исключение:
    нормализация ответов стенда — обязанность этого адаптера.
    """
    model_config = ConfigDict(extra="allow")
    owner: Owner | None = None
    billing: Billing | None = None
    roaming: Roaming | None = None
    regional_restriction: bool | None = None
    available_services: list[AvailableService] = Field(default_factory=list)
    payment_limit: PaymentLimit | None = None
    detalization: dict | None = None

    @property
    def owner_id(self) -> str | None:
        """Доверенный идентификатор владельца, подтверждённый стендом."""
        return self.owner.msisdn if self.owner else None


# ---------------------------------------------------------------------------
# Стенд: /kb/search
# ---------------------------------------------------------------------------

class KBArticle(BaseModel):
    model_config = ConfigDict(extra="allow")
    article_id: int | None = None
    title: str | None = None
    section: str | None = None
    text: str | None = None
    score: float | None = None
    url: str | None = None


# ---------------------------------------------------------------------------
# Ошибки стенда (нормализованные)
# ---------------------------------------------------------------------------

class StandError(Exception):
    """Ошибка стенда с сохранённым статусом, кодом и текстом для абонента."""

    def __init__(self, status: int, code: int | None = None, message: str = "") -> None:
        super().__init__(message or f"Ошибка сервиса ({status})")
        self.status = status
        self.code = code
        self.message = message


class StandTimeout(StandError):
    """Стенд не ответил за отведённое время."""

    def __init__(self, message: str = "Сервис не ответил вовремя") -> None:
        super().__init__(504, code=None, message=message)


class StandUnavailable(StandError):
    """Стенд недоступен (сеть, DNS, TLS)."""

    def __init__(self, message: str = "Сервис временно недоступен") -> None:
        super().__init__(503, code=None, message=message)


# ---------------------------------------------------------------------------
# Диалоги
# ---------------------------------------------------------------------------

class ConversationSummary(BaseModel):
    id: str
    title: str
    updated_at: str  # ISO 8601


class ConversationMessage(BaseModel):
    role: str  # 'user' | 'assistant' — роль назначает сервер
    content: str
    response_id: str | None = None
    feedback_eligible: bool = False
    feedback: dict | None = None
    request_id: str | None = None
    blocks: list[dict] | None = None
    operation: dict | None = None


class ConversationDetail(ConversationSummary):
    messages: list[ConversationMessage] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Порты (см. контракт)
# ---------------------------------------------------------------------------

class ProfileReader(Protocol):
    async def get_profile(self, access_token: str) -> ProfileSnapshot: ...


class KnowledgeSearch(Protocol):
    async def search(self, access_token: str, query: str, limit: int = 5) -> list[KBArticle]: ...


class ConversationRepository(Protocol):
    async def create(self, owner_id: str, title: str | None = None) -> ConversationDetail: ...

    async def list(self, owner_id: str) -> list[ConversationSummary]: ...

    async def get(self, owner_id: str, conversation_id: str) -> ConversationDetail | None: ...

    async def append(self, owner_id: str, conversation_id: str, role: str, content: str) -> bool: ...
