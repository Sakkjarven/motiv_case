"""Profile evidence and action eligibility with offline billing fixtures."""

from datetime import datetime, timezone

import pytest

from agent.dialog_contracts import Pending, Slots, TopicRequest, TurnContext
from agent.evidence_profile import collect_profile_evidence, needs_apn_article, request_needs_profile
from agent.intent_classifier import Intent
from test_billing_domain import add_service, offer, profile


NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)
EMPTY_SLOTS = dict(destination=None, charge_ordinal=None, day=None, symptom=None,
                   aspect=None, service_name=None, step_result=None)


def request(topic="internet", *, intent=None, refers_to=None, **slots):
    return TopicRequest(topic=topic, intent=intent, refers_to=refers_to, needs_articles=False,
                        slots=Slots(**(EMPTY_SLOTS | slots)))


def buttons(result, kind):
    return [button for event in result.events for button in event.get("buttons", []) if button["kind"] == kind]


@pytest.mark.parametrize("cause, expected", [
    (1, "В регионе действует ограничение"),
    (2, "На SIM действует период охлаждения"),
    (3, "Абонплата ещё не списана"),
    (4, "Пакет интернета исчерпан"),
    (5, "Баланс отрицательный"),
    (6, "Услуга «Мобильный интернет» не активна"),
    (7, "Активен «Доступный интернет»"),
    (8, "Профиль не показал причину"),
])
def test_internet_evidence_preserves_the_eight_cause_order(cause, expected):
    snapshot = profile()
    snapshot["regional_restriction"] = cause == 1
    if cause <= 4:
        snapshot["billing"]["resourcePack"][0]["volume"] = 0
    if cause <= 3:
        snapshot["roaming"]["status_id"] = 3
    if cause <= 5:
        snapshot["billing"]["balance"][0]["sum"] = "-50"
    if cause <= 6:
        snapshot["billing"]["services"]["service"].clear()
    if cause <= 7:
        add_service(snapshot, 2027)
    if cause <= 2:
        add_service(snapshot, 2207)
    topic_request = request(intent=Intent.INTERNET_DOWN)
    result = collect_profile_evidence(topic_request, TurnContext(), profile=snapshot, now=NOW)
    diagnosis = next(fact for fact in result.facts if fact.id == "internet_diagnosis")
    assert diagnosis.display_value.startswith(expected)
    assert needs_apn_article(topic_request, result) is (cause == 8)
    if cause == 1:
        assert buttons(result, "link")[0]["url"] == "https://whitelist.motivtelecom.ru/"


def test_negative_balance_has_exact_topup_only_when_the_limit_is_confirmed():
    snapshot = profile()
    snapshot["billing"]["balance"][0]["sum"] = "-50"
    turn_request = request(intent=Intent.INTERNET_DOWN)
    result = collect_profile_evidence(turn_request, TurnContext(), profile=snapshot, now=NOW)
    assert any(fact.kind == "minimum_topup" and fact.display_value == "60,00 ₽" for fact in result.facts)
    assert buttons(result, "topup")[0]["amount"] == 60
    del snapshot["payment_limit"]
    result = collect_profile_evidence(turn_request, TurnContext(), profile=snapshot, now=NOW)
    assert "payment_limit_unknown" in result.missing
    assert not buttons(result, "topup")


def test_missing_subscription_fee_preserves_the_known_diagnosis_without_guessing_an_amount():
    snapshot = profile()
    snapshot["billing"]["resourcePack"][0]["volume"] = 0
    snapshot["roaming"] = {"status_id": 3}
    result = collect_profile_evidence(request(intent=Intent.INTERNET_DOWN), TurnContext(), profile=snapshot, now=NOW)
    assert "subscription_kopecks" in result.missing
    assert any(fact.id == "internet_diagnosis" for fact in result.facts)
    assert not any(fact.kind == "minimum_topup" for fact in result.facts)
    assert not buttons(result, "topup")


def test_conflicting_call_statuses_do_not_trigger_the_internet_regulation():
    snapshot = profile()
    add_service(snapshot, 1)
    add_service(snapshot, 1, key="ownTariffService", blocked=True)
    add_service(snapshot, 1256)
    result = collect_profile_evidence(request("calls", intent=Intent.INTERNET_DOWN, symptom="outgoing"),
                                      TurnContext(), profile=snapshot, now=NOW)
    assert "outgoing_calls" in result.missing
    assert any(fact.id == "incoming_calls" for fact in result.facts)
    assert all(fact.kind != "diagnosis" for fact in result.facts)
    assert any("покрытие" in fact.display_value for fact in result.facts)


def test_apn_failure_is_a_user_report_and_only_offers_an_operator():
    topic_request = request(refers_to="pending-apn", step_result="not_helped")
    context = TurnContext(pending=Pending(id="pending-apn", kind="apn_result", question="Помогли настройки?"))
    assert not request_needs_profile(topic_request, context)
    result = collect_profile_evidence(topic_request, context, profile=None, now=NOW)
    assert result.next_step.kind == "offer_operator"
    assert len(result.checks) == 1 and result.checks[0].source == "user_report"
    assert buttons(result, "reply")
    assert all(event["type"] != "handoff" for event in result.events)


def test_service_action_only_uses_an_exact_eligible_catalog_offer():
    snapshot = profile()
    snapshot["available_services"] = [offer(1740, "230", name="Пакет интернета 3 ГБ", conditions="Действует до списания.")]
    activate = request("services", intent=Intent.ACTIVATE_SERVICE, service_name="3 ГБ")
    result = collect_profile_evidence(activate, TurnContext(), profile=snapshot, now=NOW)
    assert {fact.kind for fact in result.facts} >= {"status", "service_price", "service_terms"}
    assert all(fact.subject_ref == "service_1740" for fact in result.facts)
    assert buttons(result, "service") == [{"kind": "service", "label": "Подключить", "service_id": 1740, "action": "activate"}]
    snapshot["available_services"][0]["can_activate"] = False
    result = collect_profile_evidence(activate, TurnContext(), profile=snapshot, now=NOW)
    assert "service_action_unavailable" in result.missing and not buttons(result, "service")
    snapshot["available_services"][0]["conditions"] = "Bearer private-token-should-not-leak"
    result = collect_profile_evidence(activate, TurnContext(), profile=snapshot, now=NOW)
    assert "private-token-should-not-leak" not in result.model_dump_json()


def test_package_totals_and_conflicting_scheduled_charge_dates():
    snapshot = profile()
    snapshot["billing"]["resourcePack"].extend([
        {"unit_name": "ГБ", "volume": "0.5"}, {"unit_name": "мин", "volume": 40},
        {"unit_name": "SMS", "volume": 0},
    ])
    result = collect_profile_evidence(request(intent=Intent.PACKAGE_LIMIT), TurnContext(), profile=snapshot, now=NOW)
    assert {fact.id: fact.display_value for fact in result.facts} == {"internet_gb": "13 ГБ", "minutes": "40 мин", "sms": "0 SMS"}
    snapshot["roaming"]["charge_date"] = "2026-12-20"
    snapshot["billing"]["tariff"] = {"tariffPlan": {"nextChargeDate": "20.12.2026"}}
    date_request = request("tariff", intent=Intent.CHARGE_DATE)
    result = collect_profile_evidence(date_request, TurnContext(), profile=snapshot, now=NOW)
    assert result.facts[0].display_value == "20.12.2026"
    snapshot["billing"]["tariff"]["tariffPlan"]["nextChargeDate"] = "21.12.2026"
    result = collect_profile_evidence(date_request, TurnContext(), profile=snapshot, now=NOW)
    assert "next_charge_date" in result.missing and not result.facts
