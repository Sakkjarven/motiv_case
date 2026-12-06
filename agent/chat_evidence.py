"""Collect fresh subscriber evidence using the read-only stand port."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

import httpx

if __package__:
    from .contracts import StandError
    from .chat_scenarios import message, operator_button
    from .dialog_contracts import EvidenceBundle, EvidenceReadPort, NextStep, TopicRequest, TurnContext, Understanding
    from .evidence_charges import collect_charge_evidence
    from .evidence_knowledge import collect_knowledge, resolve_knowledge_context
    from .evidence_profile import collect_profile_evidence, needs_apn_article, request_needs_profile
    from .intent_classifier import Intent
    from .stand_reads import StandProtocolError
else:
    from contracts import StandError
    from chat_scenarios import message, operator_button
    from dialog_contracts import EvidenceBundle, EvidenceReadPort, NextStep, TopicRequest, TurnContext, Understanding
    from evidence_charges import collect_charge_evidence
    from evidence_knowledge import collect_knowledge, resolve_knowledge_context
    from evidence_profile import collect_profile_evidence, needs_apn_article, request_needs_profile
    from intent_classifier import Intent
    from stand_reads import StandProtocolError


_CONTINUATIONS = {"clarify_answer", "correction", "followup"}
_GENERIC_TOPICS = {"conversation", "other_motiv"}
_RESULT_TOPICS = {"apn_result": {"internet"}, "airplane_mode_result": {"calls", "connection"}}


def _charge_subjects(request: TopicRequest, context: TurnContext) -> set[str]:
    if not request.refers_to or request.slots.day or request.slots.charge_month or request.slots.charge_ordinal:
        return set()
    if request.topic != "charges" and request.topic not in _GENERIC_TOPICS:
        return set()
    subjects = {
        fact.subject_ref for fact in context.fact_refs
        if fact.source == "profile" and fact.subject_ref and fact.subject_ref.startswith("charge.")
        and request.refers_to in {fact.id, fact.subject_ref}
    }
    return {request.refers_to} if request.refers_to in subjects else subjects


def _resolve_request(request: TopicRequest, context: TurnContext, act: str) -> TopicRequest | None:
    slots = request.slots.model_copy()
    topic = request.topic
    pending = context.pending
    focus = context.focus
    continuation = act in _CONTINUATIONS
    charge_subjects = _charge_subjects(request, context) if continuation else set()
    if len(charge_subjects) > 1:
        return None
    if charge_subjects:
        return request.model_copy(update={"topic": "charges", "refers_to": next(iter(charge_subjects))})
    if (act == "followup" and request.intent == Intent.CHARGE_DATE and topic == "charges"
            and not (request.refers_to or slots.day or slots.charge_ordinal)
            and any(fact.kind == "charge_amount" for fact in context.fact_refs)
            and any(fact.id == "internet_diagnosis" for fact in context.fact_refs)):
        return None
    if request.refers_to and request.refers_to.startswith("charge."):
        request = request.model_copy(update={"refers_to": None})

    if slots.step_result is not None:
        # A claimed result only applies to the actual question already on the server.
        valid_result = (
            continuation and pending is not None and pending.kind in _RESULT_TOPICS
            and slots.step_result in {"helped", "not_helped"}
            and request.refers_to in {None, pending.id, focus.id if focus else None}
            and (topic in _GENERIC_TOPICS or topic in _RESULT_TOPICS[pending.kind])
        )
        if not valid_result:
            slots.step_result = None

    if continuation and pending and request.refers_to in {None, pending.id} and topic in _GENERIC_TOPICS:
        if pending.kind == "symptom" and slots.symptom:
            topic = "internet" if slots.symptom in {"internet_down", "slow"} else "connection"
        elif pending.kind == "apn_result" and slots.step_result:
            topic = "internet"
        elif pending.kind == "airplane_mode_result" and slots.step_result:
            topic = "connection"

    linked_focus = focus and (
        (topic == focus.topic and request.refers_to in {None, focus.id, pending.id if pending else None})
        or (topic in _GENERIC_TOPICS and request.refers_to == focus.id)
    )
    if continuation and linked_focus:
        topic = focus.topic
        for field in ("destination", "service_name", "aspect", "symptom"):
            if getattr(slots, field) is None:
                setattr(slots, field, getattr(focus.slots, field))
        if topic == "charges" and request.intent != Intent.CHARGE_DATE and slots.charge_month is None:
            if slots.day is None and slots.charge_ordinal is None:
                slots.day = focus.slots.day
                slots.charge_month = focus.slots.charge_month
                slots.charge_year = focus.slots.charge_year
                slots.charge_ordinal = focus.slots.charge_ordinal
            elif slots.day is None and request.refers_to == focus.id and act == "followup":
                slots.day = focus.slots.day
                slots.charge_month = focus.slots.charge_month
                slots.charge_year = focus.slots.charge_year

    if topic == "internet" and slots.symptom in {"no_network", "outgoing", "incoming"}:
        topic = "connection" if slots.symptom == "no_network" else "calls"

    return request.model_copy(update={"topic": topic, "slots": slots})


def _is_charge_history(request: TopicRequest) -> bool:
    if request.topic == "charges":
        has_selector = request.slots.day or request.slots.charge_ordinal
        has_subject = request.refers_to and request.refers_to.startswith("charge.")
        return request.intent != Intent.CHARGE_DATE or bool(has_selector or has_subject)
    if request.topic in {"payment", "tariff"} and request.intent == Intent.CHARGE_DATE:
        return bool(request.slots.day or request.slots.charge_ordinal)
    return request.intent == Intent.DISPUTE_CHARGE and request.topic in {"payment", "other_motiv"}


async def _read_profile(stand: EvidenceReadPort) -> Mapping | None:
    try:
        profile = await stand.read_profile()
    except (httpx.HTTPError, StandProtocolError, StandError, OSError):
        return None
    return profile if isinstance(profile, Mapping) else None


def _merge(bundles: list[EvidenceBundle]) -> EvidenceBundle:
    facts = {}
    articles = {}
    missing = {}
    checks = []
    events = []
    next_step = None
    for bundle in bundles:
        for fact in bundle.facts:
            facts.setdefault(fact.id, fact)
        for article in bundle.articles:
            articles.setdefault(article.article_id, article)
        missing.update(dict.fromkeys(bundle.missing))
        checks.extend(check for check in bundle.checks if check not in checks)
        events.extend([event for event in bundle.events if event not in events])
        if next_step is None or (bundle.next_step and bundle.next_step.kind == "offer_topup"
                                 and next_step.kind in {"ask", "advise"} and next_step.pending_kind != "sim_cooldown"):
            next_step = bundle.next_step
    represented = {event.get("text") for event in events if event.get("type") == "message"}
    for bundle in bundles:
        step = bundle.next_step
        if step and step != next_step and step.kind in {"advise", "offer_service"} and step.guidance not in represented:
            events.append({"type": "message", "text": step.guidance})
            represented.add(step.guidance)
    return EvidenceBundle(
        facts=list(facts.values()), articles=list(articles.values()), missing=list(missing),
        checks=checks, next_step=next_step, events=events,
    )


async def collect_evidence(
    interpretation: Understanding,
    context: TurnContext,
    *,
    stand: EvidenceReadPort,
    now: datetime,
) -> EvidenceBundle:
    """Use a session-bound port and an aware clock to collect fresh facts for one turn."""
    if not interpretation.requests or interpretation.scope != "motiv" or interpretation.act == "social":
        return EvidenceBundle()
    if now.utcoffset() is None:
        raise ValueError("collect_evidence requires an aware datetime")

    resolved = [_resolve_request(request, context, interpretation.act) for request in interpretation.requests]
    normalized = interpretation.model_copy(update={"requests": [request for request in resolved if request is not None]})
    normalized = resolve_knowledge_context(normalized, context)
    requests = normalized.requests
    history = [request for request in requests if _is_charge_history(request)]
    needs_profile = bool(history) or any(request_needs_profile(request, context) for request in requests)
    profile = await _read_profile(stand) if needs_profile else None
    bundles = [EvidenceBundle(missing=["profile_unavailable"])] if needs_profile and profile is None else []
    if None in resolved:
        bundles.append(EvidenceBundle(missing=["charge_reference_ambiguous"], next_step=NextStep(
            kind="ask", guidance="Уточните, о каком списании или событии вы спрашиваете?",
        )))
    apn_results = []
    for request in requests:
        if _is_charge_history(request):
            if history:
                bundles.append(collect_charge_evidence(profile, history, now, context))
                history = []
            continue
        result = collect_profile_evidence(request, context, profile=profile, now=now)
        bundles.append(result)
        if needs_apn_article(request, result):
            apn_results.append(result)
    knowledge = await collect_knowledge(normalized, context, stand=stand, now=now, include_apn=bool(apn_results))
    if "kb_apn_instruction" in knowledge.missing:
        for result in apn_results:
            result.next_step = NextStep(kind="advise", guidance="Подтверждённая инструкция по настройке APN сейчас недоступна.")
            result.events = [event for event in result.events if event.get("type") != "message"]
    if "kb_tethering_instruction" in knowledge.missing and (
        knowledge.next_step is None or "инструкц" in (knowledge.next_step.guidance or "").casefold()
    ):
        # Keep one short statement and a concrete next step instead of two
        # near-identical "instruction unavailable" sentences.
        knowledge.events = [event for event in knowledge.events if event.get("type") != "message"]
        knowledge.events.append(message("Проверенной инструкции по настройке раздачи сейчас нет.",
                                        [operator_button()]))
        knowledge.next_step = NextStep(
            kind="ask", guidance="Проверьте настройки точки доступа APN. Сообщите, помогло ли это.",
            pending_kind="apn_result",
        )
    bundles.append(knowledge)
    return _merge(bundles)
