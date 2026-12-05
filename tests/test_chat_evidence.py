"""Exercise the facts port with a fake stand and typed turn input."""

from datetime import datetime, timezone

import pytest

from agent.chat_evidence import collect_evidence
from agent.dialog_contracts import Fact, Focus, Pending, Slots, TopicRequest, TurnContext, Understanding
from agent.intent_classifier import Intent


NOW = datetime(2026, 12, 5, 19, 15, tzinfo=timezone.utc)
EMPTY_SLOTS = dict(destination=None, charge_ordinal=None, day=None, symptom=None,
                   aspect=None, service_name=None, step_result=None)


def request(topic, *, intent=None, refers_to=None, needs_articles=False, **slots):
    return TopicRequest(topic=topic, intent=intent, refers_to=refers_to, needs_articles=needs_articles,
                        slots=Slots(**(EMPTY_SLOTS | slots)))


def turn(*requests, act="new_request", scope="motiv"):
    return Understanding(scope=scope, act=act, requests=list(requests))


class Stand:
    def __init__(self, profile=None):
        self.profile = profile
        self.profile_reads = 0
        self.kb_queries = []

    async def read_profile(self):
        self.profile_reads += 1
        if isinstance(self.profile, Exception):
            raise self.profile
        return self.profile

    async def search_evidence_kb(self, query):
        self.kb_queries.append(query)
        return []


def subscriber_profile():
    return {
        "owner": {"full_name": "PRIVATE-OWNER", "subscriber_number": "89999999999"},
        "billing": {
            "balance": [{"sum": "120.00"}],
            "resourcePack": [{"unit_name": "ГБ", "volume": 0}],
            "services": {"service": [{"id": 1244, "is_blocked": False}, {"id": 1, "is_blocked": False}],
                         "ownTariffService": []},
        },
        "roaming": {"status_id": 3, "tariff": {"constructor": {"abon": "313"}}, "charge_date": "2026-12-20"},
        "regional_restriction": False,
        "payment_limit": {"left_rub": 1000},
        "available_services": [],
        "detalization": {"operations": [
            {"type": "fee", "date": "2026-12-06T00:02:00", "price": 50},
            {"type": "fee", "date": "2026-12-05T23:58:00", "price": 28},
            {"type": "call", "date": "2026-12-05T23:58:00", "price": 0},
        ]},
    }


@pytest.mark.asyncio
async def test_two_topics_share_profile_and_return_independent_facts():
    stand = Stand(subscriber_profile())
    result = await collect_evidence(
        turn(request("internet", intent=Intent.INTERNET_DOWN), request("charges", day="yesterday")),
        TurnContext(), stand=stand, now=NOW,
    )
    amounts = {(fact.kind, fact.display_value) for fact in result.facts}
    assert ("minimum_topup", "193,01 ₽") in amounts
    assert ("charge_amount", "28,00 ₽") in amounts
    assert ("charge_amount", "50,00 ₽") not in amounts
    assert all(fact.as_of == NOW and fact.subject_ref for fact in result.facts)
    assert any(button.get("amount") == 193.01 for event in result.events for button in event.get("buttons", []))
    assert {event["type"] for event in result.events} <= {"card", "message"}
    projection = result.model_dump_json(exclude={"events"})
    assert "PRIVATE-OWNER" not in projection and "89999999999" not in projection
    assert stand.profile_reads == 1 and stand.kb_queries == []


@pytest.mark.asyncio
async def test_pending_network_symptom_checks_calls_without_an_internet_diagnosis():
    stand = Stand(subscriber_profile())
    context = TurnContext(pending=Pending(id="p1", kind="symptom", question="Что не работает?"))
    result = await collect_evidence(
        turn(request("conversation", refers_to="p1", symptom="no_network"), act="clarify_answer"),
        context, stand=stand, now=NOW,
    )
    assert stand.profile_reads == 1 and stand.kb_queries == []
    assert any(check.source == "profile" for check in result.checks)
    assert result.next_step is not None and "авиарежим" in result.next_step.guidance.casefold()
    assert all(fact.kind != "minimum_topup" for fact in result.facts)
    assert not any(event["type"] == "handoff" for event in result.events)


@pytest.mark.asyncio
async def test_roaming_calls_followup_uses_focus_and_reads_service_availability():
    stand = Stand()
    context = TurnContext(focus=Focus(id="trip", topic="roaming", slots=request("roaming", destination="Турция").slots))
    result = await collect_evidence(
        turn(request("calls", refers_to="trip", aspect="calls", needs_articles=True), act="followup"),
        context, stand=stand, now=NOW,
    )
    assert stand.profile_reads == 1
    assert [(query.topic, query.destination, query.aspect) for query in stand.kb_queries] == [
        ("roaming", "Турция", "calls"),
    ]
    assert not any(fact.kind == "kb_number" for fact in result.facts)


@pytest.mark.asyncio
async def test_profile_failure_does_not_promote_a_saved_balance_or_block_knowledge():
    stand = Stand(TimeoutError("PRIVATE-ERROR"))
    context = TurnContext(fact_refs=[Fact(id="balance", kind="balance", label="Баланс", display_value="700 ₽",
                                         source="profile", as_of=NOW, subject_ref="subscriber")])
    result = await collect_evidence(
        turn(request("balance"), request("roaming", destination="Турция", aspect="calls", needs_articles=True)),
        context, stand=stand, now=NOW,
    )
    assert stand.profile_reads == 1 and len(stand.kb_queries) == 1
    assert "profile_unavailable" in result.missing
    assert all(fact.kind != "balance" for fact in result.facts)
    assert "PRIVATE-ERROR" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_charge_reference_is_resolved_against_the_fresh_operations():
    stand = Stand(subscriber_profile())
    first = await collect_evidence(turn(request("charges")), TurnContext(), stand=stand, now=NOW)
    saved = next(fact for fact in first.facts if fact.kind == "charge_amount")
    assert saved.display_value == "50,00 ₽"
    stand.profile["detalization"]["operations"].insert(0, {"type": "fee", "date": "2026-12-06T00:12:00", "price": 90})

    result = await collect_evidence(
        turn(request("charges", intent=Intent.CHARGE_DATE, refers_to=saved.id), act="followup"),
        TurnContext(fact_refs=[saved]), stand=stand, now=NOW,
    )
    charge = next(fact for fact in result.facts if fact.kind == "charge_amount")
    assert charge.subject_ref == saved.subject_ref and charge.display_value == "50,00 ₽"
    assert stand.profile_reads == 2

    ambiguous = saved.model_copy(update={"subject_ref": "charge.another"})
    result = await collect_evidence(
        turn(request("charges", intent=Intent.CHARGE_DATE, refers_to=saved.id), act="followup"),
        TurnContext(fact_refs=[saved, ambiguous]), stand=stand, now=NOW,
    )
    assert result.next_step is not None and result.next_step.kind == "ask"
    assert not result.facts and stand.profile_reads == 2


@pytest.mark.asyncio
async def test_apn_is_requested_once_after_the_billing_checks_pass():
    profile = subscriber_profile()
    profile["billing"]["resourcePack"][0]["volume"] = 2
    stand = Stand(profile)
    result = await collect_evidence(
        turn(request("internet", intent=Intent.INTERNET_DOWN),
             request("device", intent=Intent.DEVICE_SETTINGS, needs_articles=True)),
        TurnContext(), stand=stand, now=NOW,
    )
    assert stand.profile_reads == 1
    assert [query.topic for query in stand.kb_queries] == ["apn"]
    assert result.next_step is not None and "APN" in result.next_step.guidance


@pytest.mark.asyncio
@pytest.mark.parametrize("interpretation", [turn(act="social"), turn(scope="off_topic", act="off_topic")])
async def test_social_and_off_topic_turns_do_not_call_the_stand(interpretation):
    stand = Stand()
    result = await collect_evidence(interpretation, TurnContext(), stand=stand, now=NOW)
    assert not any(result.model_dump().values())
    assert stand.profile_reads == 0 and stand.kb_queries == []
