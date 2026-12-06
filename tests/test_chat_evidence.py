"""Exercise the facts port with a fake stand and typed turn input."""

from datetime import datetime, timezone

import pytest

from agent.chat_evidence import collect_evidence
from agent.dialog_contracts import Fact, Focus, Pending, Slots, TopicRequest, TurnContext, Understanding
from agent.intent_classifier import Intent
from test_billing_domain import offer


NOW = datetime(2026, 12, 5, 19, 15, tzinfo=timezone.utc)
EMPTY_SLOTS = dict(destination=None, charge_ordinal=None, day=None, symptom=None,
                   aspect=None, service_name=None, step_result=None)


def request(topic, *, intent=None, refers_to=None, needs_articles=False, **slots):
    return TopicRequest(topic=topic, intent=intent, refers_to=refers_to, needs_articles=needs_articles,
                        slots=Slots(**(EMPTY_SLOTS | slots)))


def turn(*requests, act="new_request", scope="motiv"):
    return Understanding(scope=scope, act=act, requests=list(requests))


class Stand:
    def __init__(self, profile=None, articles=()):
        self.profile = profile
        self.articles = articles
        self.profile_reads = 0
        self.kb_queries = []

    async def read_profile(self):
        self.profile_reads += 1
        if isinstance(self.profile, Exception):
            raise self.profile
        return self.profile

    async def search_evidence_kb(self, query):
        self.kb_queries.append(query)
        if isinstance(self.articles, Exception):
            raise self.articles
        return list(self.articles)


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
async def test_roaming_calls_followup_uses_focus_without_reading_the_profile():
    stand = Stand()
    context = TurnContext(focus=Focus(id="trip", topic="roaming", slots=request("roaming", destination="Турция").slots))
    result = await collect_evidence(
        turn(request("calls", refers_to="trip", aspect="calls", needs_articles=True), act="followup"),
        context, stand=stand, now=NOW,
    )
    assert stand.profile_reads == 0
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
    assert "kb_apn_instruction" in result.missing
    assert not any(button.get("label") == "Не помогло" for event in result.events for button in event.get("buttons", ()))


@pytest.mark.asyncio
@pytest.mark.parametrize("interpretation", [turn(act="social"), turn(scope="off_topic", act="off_topic")])
async def test_social_and_off_topic_turns_do_not_call_the_stand(interpretation):
    stand = Stand()
    result = await collect_evidence(interpretation, TurnContext(), stand=stand, now=NOW)
    assert not any(result.model_dump().values())
    assert stand.profile_reads == 0 and stand.kb_queries == []


def actions(bundle, kind):
    return [button for event in bundle.events for button in event.get("buttons", ()) if button["kind"] == kind]


@pytest.mark.asyncio
async def test_cooling_beats_exhaustion_and_new_sms_report_gets_a_fresh_check():
    snapshot = subscriber_profile()
    active = snapshot["billing"]["services"]["service"]
    active.append({"id": 2208, "is_blocked": False})
    stand = Stand(snapshot)
    inquiry = turn(request("internet", intent=Intent.INTERNET_DOWN, cooldown_check="package_purchase"))
    result = await collect_evidence(inquiry, TurnContext(), stand=stand, now=NOW)
    assert result.next_step.pending_kind == "sim_cooldown"
    assert "Покупка пакета не снимает охлаждение" in result.next_step.guidance
    assert "sim_verification_url_unavailable" in result.missing
    assert not actions(result, "service") and not actions(result, "topup") and not actions(result, "link")

    completed = turn(request("internet", intent=Intent.INTERNET_DOWN, cooldown_check="sms_completed"), act="followup")
    active_report = await collect_evidence(completed, TurnContext(), stand=stand, now=NOW)
    assert active_report.next_step.kind == "offer_operator"
    assert any(item.source == "user_report" for item in active_report.checks)
    active.pop()
    refreshed = await collect_evidence(completed, TurnContext(), stand=stand, now=NOW)
    assert any(item.source == "profile" and item.label == "Период охлаждения SIM" and item.result == "Нет"
               for item in refreshed.checks)
    assert any(item.source == "user_report" for item in refreshed.checks)
    assert actions(refreshed, "topup")[0]["amount"] == 193.01
    assert stand.profile_reads == 3 and not stand.kb_queries


@pytest.mark.asyncio
@pytest.mark.parametrize("status, balance, limit, missing, expected", [
    (3, "120", "193.01", None, 193.01),
    (None, "-50", "100", None, 60),
    (3, "120", "193", "payment_limit_exceeded", None),
    (3, "120", None, "payment_limit_unknown", None),
    (3, "312.99", "12", None, 1),
])
async def test_explicit_calculation_uses_fresh_billing_and_limit(status, balance, limit, missing, expected):
    snapshot = subscriber_profile()
    snapshot["billing"]["balance"][0]["sum"] = balance
    if status is None:
        del snapshot["roaming"]["status_id"]
    snapshot["payment_limit"]["left_rub"] = limit
    stand = Stand(snapshot)
    chosen = await collect_evidence(turn(request("payment", payment_goal="choose_amount")),
                                    TurnContext(), stand=stand, now=NOW)
    assert not any(fact.kind == "minimum_topup" for fact in chosen.facts)
    result = await collect_evidence(turn(request("payment", payment_goal="calculate_amount")),
                                    TurnContext(), stand=stand, now=NOW)
    assert [button["amount"] for button in actions(result, "topup")] == ([expected] if expected else [])
    if missing:
        assert missing in result.missing
    assert stand.profile_reads == 2 and not stand.kb_queries


@pytest.mark.asyncio
async def test_post_payment_advice_requires_fresh_subscription_status_and_restored_package():
    snapshot = subscriber_profile()
    stand = Stand(snapshot)
    inquiry = turn(request("internet", intent=Intent.INTERNET_DOWN))
    first = await collect_evidence(inquiry, TurnContext(), stand=stand, now=NOW)
    assert "авиарежим" not in first.next_step.guidance
    context = TurnContext(fact_refs=first.facts)
    del snapshot["roaming"]["status_id"]
    snapshot["billing"]["resourcePack"][0]["volume"] = 10
    refreshed = await collect_evidence(inquiry, context, stand=stand, now=NOW)
    assert "авиарежим" in refreshed.next_step.guidance
    assert any(fact.id == "internet_gb" and fact.display_value == "10 ГБ" for fact in refreshed.facts)
    assert not stand.kb_queries and not actions(refreshed, "topup")


@pytest.mark.asyncio
async def test_subscription_scope_and_call_status_use_only_their_documented_sources():
    snapshot = subscriber_profile()
    snapshot["available_services"] = [
        offer(1244, 0, active=True, name="Мобильный интернет", period="бесплатно"),
        offer(2027, 0, active=True, name="Доступный интернет", period="бесплатно"),
        offer(2101, 3, active=True, name="Мелодия вместо гудка", period="в сутки"),
        offer(2102, 15, name="Гороскоп дня", period="в сутки"),
        offer(1740, 230, active=True, name="Пакет интернета 3 ГБ"),
    ]
    snapshot["billing"]["services"]["ownTariffService"] = [
        {"id": 1910, "fullName": "Интернет-пакет по тарифу", "is_blocked": False},
        {"id": 1256, "fullName": "Входящие звонки", "is_blocked": True},
    ]
    snapshot["detalization"]["operations"] = [
        {"type": "fee", "date": "2026-12-06T00:02:00", "name": "Абонплата", "price": 313},
        {"type": "fee", "date": "2026-12-06T00:01:00", "service_id": 1740, "price": 230},
        {"type": "fee", "date": "2026-12-06T00:00:00", "service_id": 2101, "price": 3},
        {"type": "fee", "date": "2026-12-06T00:01:30", "service_id": 2102, "price": 15},
    ]
    stand = Stand(snapshot)
    paid = request("services", service_view="paid_subscriptions")
    result = await collect_evidence(turn(paid, request("services", service_view="tariff_included"), request("calls")),
                                    TurnContext(), stand=stand, now=NOW)
    cards = {event["title"]: event["rows"] for event in result.events if event["type"] == "card"}
    assert cards["Подключённые платные подписки"] == [{"label": "Мелодия вместо гудка", "value": "3,00 ₽, в сутки"}]
    assert {row["label"] for row in cards["Услуги, входящие в тариф"]} == {"Интернет-пакет по тарифу", "Входящие звонки"}
    assert any(fact.id == "incoming_calls" and fact.display_value == "Ограничены по профилю" for fact in result.facts)
    focus = Focus(id="paid", topic="services", slots=paid.slots)
    context = TurnContext(focus=focus, fact_refs=result.facts)
    snapshot["available_services"][3]["is_active"] = True  # A newer subscription was not in the displayed set.
    charges = await collect_evidence(turn(request("charges", refers_to="paid", charge_scope="paid_subscriptions"),
                                          act="followup"), context, stand=stand, now=NOW)
    assert [fact.display_value for fact in charges.facts if fact.kind == "charge_amount"] == ["3,00 ₽"]
    assert actions(charges, "service")[0]["service_id"] == 2101
    assert stand.profile_reads == 2


@pytest.mark.asyncio
async def test_exhaustion_uses_two_confirmed_offers_and_remaining_mode_only_shows_balances():
    snapshot = subscriber_profile()
    del snapshot["roaming"]["status_id"]
    snapshot["billing"]["balance"][0]["sum"] = "540"
    snapshot["available_services"] = [offer(1740, 230, name="Пакет интернета 3 ГБ"),
                                      offer(1249, 450, name="Досрочная перезагрузка тарифа")]
    stand = Stand(snapshot)
    exhausted = await collect_evidence(turn(request("internet", intent=Intent.PACKAGE_LIMIT, package_exhausted=True)),
                                       TurnContext(), stand=stand, now=NOW)
    assert {button["service_id"] for button in actions(exhausted, "service")} == {1740, 1249}
    assert {fact.display_value for fact in exhausted.facts if fact.kind == "service_price"} == {"230,00 ₽", "450,00 ₽"}
    assert any(fact.id == "next_charge_date" for fact in exhausted.facts)
    remaining = await collect_evidence(turn(request("internet", intent=Intent.PACKAGE_LIMIT, package_exhausted=False)),
                                       TurnContext(), stand=stand, now=NOW)
    assert any(fact.id == "internet_gb" and fact.display_value == "0 ГБ" for fact in remaining.facts)
    assert not actions(remaining, "service")


@pytest.mark.asyncio
@pytest.mark.parametrize("article, confirmed", [([], False), ([{"title": "Белый список МОТИВ", "text": "RuTube входит в белый список МОТИВ."}], True)])
async def test_rutube_availability_comes_from_scoped_kb_or_stays_unknown(article, confirmed):
    stand = Stand(articles=article)
    result = await collect_evidence(turn(request("internet", device_topic="white_list", resource="rutube")),
                                    TurnContext(), stand=stand, now=NOW)
    assert bool(result.facts) is confirmed
    assert ("rutube_availability" in result.missing) is not confirmed
    assert [(query.topic, query.resource) for query in stand.kb_queries] == [("white_list", "rutube")]
    assert actions(result, "link")[0]["url"] == "https://whitelist.motivtelecom.ru/"


@pytest.mark.asyncio
async def test_apn_and_tethering_search_for_different_instructions_and_distinguish_kb_failure():
    stand = Stand(articles=[
        {"title": "Настройки APN", "text": "Укажите точку доступа APN: inet.ycc.ru."},
        {"title": "Режим модема", "text": "Включите режим модема в настройках сети."},
    ])
    apn = await collect_evidence(turn(request("device", device_topic="apn")), TurnContext(), stand=stand, now=NOW)
    assert len(apn.articles) == 1 and "inet.ycc.ru" in apn.articles[0].excerpt
    tether = turn(request("device", device_topic="tethering"))
    result = await collect_evidence(tether, TurnContext(), stand=stand, now=NOW)
    assert [article.excerpt for article in result.articles] == ["Включите режим модема в настройках сети."]
    assert [query.topic for query in stand.kb_queries] == ["apn", "tethering"] and stand.profile_reads == 0
    stand.articles = []
    empty = await collect_evidence(tether, TurnContext(), stand=stand, now=NOW)
    stand.articles = TimeoutError("private failure")
    unavailable = await collect_evidence(tether, TurnContext(), stand=stand, now=NOW)
    assert "kb_article" in empty.missing and "kb_unavailable" not in empty.missing
    assert "kb_unavailable" in unavailable.missing
    assert "private failure" not in unavailable.model_dump_json()
