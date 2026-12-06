"""Shared runtime types for the MOTIV dialog rollout.

The model sees explicit projections of these types. In particular, SaveTurn,
EvidenceBundle.events and AnswerInput.fallback_text stay on the server.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_serializer, model_validator

if __package__:
    from .intent_classifier import Intent
    from .model_client import Completion
else:
    from intent_classifier import Intent
    from model_client import Completion


Ref = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Mention = Annotated[str, Field(min_length=1, max_length=80)]
Topic = Literal[
    "internet", "calls", "connection", "charges", "payment", "tariff",
    "balance", "services", "roaming", "device", "conversation", "other_motiv",
]
Aspect = Literal["calls", "internet", "sms", "tariff", "balance"]
MenuTopic = Literal["internet", "calls", "charges", "other"]
ActionId = Literal["apn", "tethering", "package_exhausted", "package_remaining", "topup"]
Outcome = Literal["answered", "needs_input", "off_topic", "handoff", "error"]
PendingKind = Literal[
    "symptom", "destination", "apn_result", "airplane_mode_result", "operator_confirmation",
    "service_choice", "service_catalog", "topic", "other", "sim_cooldown", "call_details", "payment_goal",
]
SIM_SMS_CHECK_LABEL = "Проверка по ссылке из SMS"
SIM_SMS_REPORTED = "Абонент сообщил, что прошёл проверку"
SERVICE_LIST_FACT_PREFIXES = ("paid_subscription_", "tariff_included_", "catalog_service_")


class DialogModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Slots(DialogModel):
    destination: Mention | None = None
    charge_ordinal: Literal["last", "previous"] | None = None
    day: Literal["today", "yesterday"] | None = None
    symptom: Literal["no_network", "outgoing", "incoming", "internet_down", "slow"] | None = None
    aspect: Aspect | None = None
    service_name: Mention | None = None
    step_result: Literal["helped", "not_helped", "accepted", "declined"] | None = None
    device_topic: Literal["apn", "tethering", "white_list"] | None = None
    payment_goal: Literal["choose_amount", "calculate_amount", "refund"] | None = None
    package_exhausted: StrictBool | None = None
    service_view: Literal["managed", "paid_subscriptions", "tariff_included", "available_subscriptions"] | None = None
    charge_scope: Literal["paid_subscriptions", "scheduled", "allowance_fee"] | None = None
    cooldown_check: Literal["package_purchase", "sms_completed", "sms_link_unavailable"] | None = None
    resource: Literal["rutube"] | None = None
    call_location: Literal["home", "work", "outdoors", "everywhere"] | None = None
    whitelist_query: Literal["availability", "timeline"] | None = None
    roaming_price: StrictBool | None = None
    charge_month: Literal["current"] | Annotated[StrictInt, Field(ge=1, le=12)] | None = None
    charge_year: Annotated[StrictInt, Field(ge=1, le=9999)] | None = None

    @model_serializer(mode="wrap")
    def serialize_slots(self, serialize):
        data = serialize(self)
        for key in ("device_topic", "payment_goal", "package_exhausted", "service_view", "charge_scope",
                    "cooldown_check", "resource", "call_location", "whitelist_query", "charge_month", "charge_year",
                    "roaming_price"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class TopicRequest(DialogModel):
    topic: Topic
    intent: Intent | None
    refers_to: Ref | None
    slots: Slots
    needs_articles: StrictBool


class Understanding(DialogModel):
    scope: Literal["motiv", "off_topic"]
    act: Literal[
        "social", "new_request", "clarify_answer", "correction",
        "followup", "operator_request", "off_topic",
    ]
    requests: list[TopicRequest] = Field(default_factory=list, max_length=3)
    # Модель недоступна, ответ собран только локальными правилами.
    degraded: bool = False

    @model_validator(mode="after")
    def check_scope(self) -> Understanding:
        if (self.scope == "off_topic") != (self.act == "off_topic"):
            raise ValueError("scope and act must agree")
        if self.act in {"off_topic", "social"} and self.requests:
            raise ValueError("off-topic and purely social turns have no service requests")
        return self


class ContextMessage(DialogModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=500)


class Focus(DialogModel):
    id: Ref
    topic: Topic
    slots: Slots
    intent: Intent | None = None


class Pending(DialogModel):
    id: Ref
    kind: PendingKind
    question: str = Field(min_length=1, max_length=500)


class Check(DialogModel):
    label: str = Field(min_length=1, max_length=120)
    result: str = Field(min_length=1, max_length=300)
    source: Literal["profile", "regulation", "kb", "user_report"]


class Fact(DialogModel):
    id: Ref
    kind: Literal[
        "balance", "subscription_fee", "minimum_topup", "date", "allowance",
        "charge_amount", "charge_label", "diagnosis", "status", "kb_number",
        "tariff_name", "service_price", "service_terms",
    ]
    label: str = Field(min_length=1, max_length=100)
    display_value: str = Field(min_length=1, max_length=300)
    source: Literal["profile", "regulation", "kb"]
    as_of: AwareDatetime
    subject_ref: Ref | None = None


class TurnContext(DialogModel):
    version: Literal[1] = 1
    revision: int = Field(default=0, ge=0, strict=True)
    focus: Focus | None = None
    related: list[Focus] = Field(default_factory=list, max_length=3)
    pending: Pending | None = None
    history: list[ContextMessage] = Field(default_factory=list, max_length=8)
    checks: list[Check] = Field(default_factory=list)
    fact_refs: list[Fact] = Field(default_factory=list)
    # Отпечаток последней показанной карточки, чтобы не повторять её два хода подряд.
    last_card: str | None = Field(default=None, max_length=64)


class TurnInput(DialogModel):
    text: str = Field(max_length=2000)
    context: TurnContext
    menu_topic: MenuTopic | None = None
    action_id: ActionId | None = None


class ArticleExcerpt(DialogModel):
    article_id: Ref
    title: str = Field(min_length=1, max_length=160)
    excerpt: str = Field(min_length=1, max_length=850)
    country: Mention | None = None
    aspect: Aspect | None = None


class NextStep(DialogModel):
    kind: Literal["ask", "advise", "offer_operator", "offer_topup", "offer_service"]
    guidance: str = Field(min_length=1, max_length=400)
    pending_kind: PendingKind | None = None


class EvidenceBundle(DialogModel):
    facts: list[Fact] = Field(default_factory=list)
    articles: list[ArticleExcerpt] = Field(default_factory=list, max_length=5)
    missing: list[str] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    next_step: NextStep | None = None
    events: list[dict[str, Any]] = Field(default_factory=list)


class AnswerInput(DialogModel):
    turn: TurnInput
    understanding: Understanding
    facts: list[Fact] = Field(default_factory=list)
    articles: list[ArticleExcerpt] = Field(default_factory=list, max_length=5)
    next_step: NextStep | None = None
    required_fact_ids: list[Ref] = Field(default_factory=list)
    required_fact_groups: list[list[Ref]] = Field(default_factory=list)
    fallback_text: str = Field(min_length=1, max_length=1800)
    allow_handoff_summary: bool = False


class DraftAnswer(DialogModel):
    text: str = Field(min_length=1, max_length=1800)
    article_ids: list[Ref] = Field(max_length=5)
    handoff_summary: str | None = Field(default=None, max_length=500)


class RenderedAnswer(DialogModel):
    text: str = Field(min_length=1, max_length=1800)
    source: Literal["model", "fallback"]
    handoff_summary: str | None = Field(default=None, max_length=500)


class SaveTurn(DialogModel):
    owner_id: str = Field(min_length=1)
    conversation_id: str = Field(min_length=1)
    revision: int = Field(ge=0, strict=True)
    user_text: str = Field(min_length=1, max_length=2000)
    assistant_text: str = Field(min_length=1, max_length=4000)
    response_id: str = Field(min_length=1)
    outcome: Outcome
    context: TurnContext


class KnowledgeQuery(DialogModel):
    topic: Literal["roaming", "apn", "tethering", "white_list", "sim_cooldown", "calls", "device", "tariff"]
    destination: Mention | None = None
    aspect: Aspect | None = None
    limit: int = Field(default=3, ge=1, le=5, strict=True)
    resource: Literal["rutube"] | None = None


class EvidenceReadPort(Protocol):
    async def read_profile(self) -> dict[str, Any]: ...

    async def search_evidence_kb(self, query: KnowledgeQuery) -> list[dict[str, Any]]: ...


class CompletionPort(Protocol):
    async def __call__(
        self, messages: list[dict], *, timeout: float, temperature: float, max_tokens: int,
    ) -> Completion: ...
