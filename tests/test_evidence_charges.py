from datetime import datetime, timezone

from agent.dialog_contracts import Slots, TopicRequest
from agent.evidence_charges import collect_charge_evidence


NOW = datetime(2026, 12, 4, 19, 5, tzinfo=timezone.utc)


def request(*, day=None, ordinal=None, refers_to=None):
    return TopicRequest(
        topic="charges", intent="dispute_charge", refers_to=refers_to, needs_articles=False,
        slots=Slots(destination=None, charge_ordinal=ordinal, day=day, symptom=None,
                    aspect=None, service_name=None, step_result=None),
    )


def row(stamp, price, kind="fee", **extra):
    return {"date": stamp, "type": kind, "price": price, **extra}


def collect(operations, *requests, **detail_flags):
    return collect_charge_evidence({"detalization": {"operations": operations, **detail_flags}}, requests, NOW)


def values(bundle, kind):
    return [fact.display_value for fact in bundle.facts if fact.kind == kind]


def test_yesterday_uses_subscriber_midnight_and_excludes_non_debits():
    bundle = collect([
        row("2026-12-03T23:59:59", 50),
        row("2026-12-03T19:00:00Z", 10),
        row("2026-12-04T23:59:59", "19.01", "call", number="89000000000", direction="incoming"),
        row("2026-12-04T23:59:59", 0, "sms"),
        row("2026-12-04T23:59:59", 100, "payment"),
        row("2026-12-04T23:59:59", 200, direction="credit"),
        row("2026-12-04T23:59:59", -100),
        row("2026-12-04T23:59:59", 100, status="pending"),
        row("2026-12-05T00:00:00", 25),
    ], request(day="yesterday"))

    assert values(bundle, "date") == ["04.12.2026", "04.12.2026 23:59", "04.12.2026 00:00"]
    assert values(bundle, "charge_amount") == ["19,01 ₽", "10,00 ₽"]
    assert bundle.missing == []
    assert "89000000000" not in bundle.model_dump_json()


def test_equal_timestamps_use_stable_source_order_for_last_and_previous():
    operations = [
        row("2026-12-04T12:00:00", 19, name="Первая услуга"),
        row("2026-12-04T12:00:00", 30, name="Вторая услуга"),
        row("2026-12-05T00:06:00", 99, name="Будущая операция"),
    ]
    last = collect(operations, request(ordinal="last"))
    previous = collect(operations, request(ordinal="previous"))

    assert values(last, "charge_amount") == ["19,00 ₽"]
    assert values(previous, "charge_amount") == ["30,00 ₽"]
    last_amount = next(fact for fact in last.facts if fact.kind == "charge_amount")
    previous_amount = next(fact for fact in previous.facts if fact.kind == "charge_amount")
    assert last_amount.subject_ref != previous_amount.subject_ref
    assert last_amount.id != previous_amount.id
    assert last == collect(operations, request(ordinal="last"))


def test_previous_absent_is_distinct_from_unconfirmed_order():
    confirmed = row("2026-12-04T12:00:00", 19)
    missing = collect([confirmed, row("2026-12-04T15:00:00", 0)], request(ordinal="previous"))
    incomplete = collect([confirmed, row("2026-12-04T15:00:00", None)], request(ordinal="previous"))
    assert missing.missing == ["charge_previous_unavailable"]
    assert "нет предпоследнего" in values(missing, "status")[0]
    assert incomplete.missing == ["charge_detail_incomplete"]
    assert "Не удалось подтвердить предпоследнее" in values(incomplete, "status")[0]
    assert not values(incomplete, "charge_amount")


def test_empty_day_incomplete_day_and_unavailable_detail_have_different_evidence():
    today = row("2026-12-05T00:00:00", 30)
    yesterday = request(day="yesterday")
    empty = collect([today, row("2026-12-05T00:01:00", None)], yesterday)
    incomplete = collect([today, row("not-a-date", 29)], yesterday)
    partial_response = collect([today], yesterday, has_more=True)
    unavailable = collect_charge_evidence({}, [yesterday], NOW)

    assert empty.missing == []
    assert values(empty, "status") == ["В доступной детализации нет платных списаний за 04.12.2026."]
    assert incomplete.missing == partial_response.missing == ["charge_detail_incomplete"]
    assert "неполная" in values(incomplete, "status")[0]
    assert unavailable.missing == ["charge_detail_unavailable"]
    assert "Детализация недоступна" in values(unavailable, "status")[0]
    assert not any(bundle.events for bundle in (empty, incomplete, unavailable))


def test_confirmed_day_rows_survive_missing_data_and_overlap_with_ordinal():
    operations = [
        row("2026-12-04T12:00:00", 10),
        row("2026-12-04T13:00:00", 20),
        row("2026-12-04T11:00:00", None),
        row("2026-12-05T00:00:00", 30),
    ]
    bundle = collect(operations, request(day="yesterday"), request(day="yesterday", ordinal="previous"))

    assert values(bundle, "charge_amount") == ["20,00 ₽", "10,00 ₽"]
    assert bundle.missing == ["charge_detail_incomplete"]
    assert len(bundle.events) == 2
    assert len(bundle.facts) == len({fact.id for fact in bundle.facts})


def test_linked_operation_is_refreshed_without_switching_to_a_newer_charge():
    original = row("2026-12-04T12:00:00", 19)
    newer = row("2026-12-04T13:00:00", 20)
    initial = collect([original], request())
    operation_ref = next(fact.subject_ref for fact in initial.facts if fact.kind == "charge_amount")
    updated = collect([newer, original], request(refers_to=operation_ref))
    absent = collect([newer], request(refers_to=operation_ref))

    assert values(updated, "charge_amount") == ["19,00 ₽"]
    assert all(fact.subject_ref == operation_ref for fact in updated.facts)
    assert not values(absent, "charge_amount")
    assert absent.missing == ["charge_reference_unavailable"]


def test_truncated_day_reports_the_number_of_confirmed_operations():
    operations = [row("2026-12-04T12:00:00", i) for i in range(1, 6)]
    bundle = collect(operations, request(day="yesterday"))

    assert values(bundle, "charge_amount") == ["1,00 ₽", "2,00 ₽", "3,00 ₽"]
    assert values(bundle, "status") == ["Показаны 3 из 5 подтверждённых списаний."]
    assert bundle.events[0]["rows"] == [{"label": "Подтверждено", "value": "5"},
                                        {"label": "Показано", "value": "3"}]


def test_operation_service_button_uses_confirmed_profile_offer_and_safe_label():
    profile = {
        "detalization": {"operations": [row("2026-12-04T12:00:00", 99, service_id=317,
                                           name="Bearer private-token https://example.com/path")]},
        "available_services": [{"id": 317, "name": "Новости", "price_rub": 99, "period": "месяц",
                                "conditions": "Стандартные условия", "is_active": True,
                                "can_activate": False, "can_deactivate": True}],
    }
    bundle = collect_charge_evidence(profile, [request()], NOW)
    assert values(bundle, "charge_label") == ["Начисление: Новости"]
    assert "private-token" not in bundle.model_dump_json()
    assert bundle.events[0]["buttons"] == [{"kind": "service", "label": "Отключить услугу",
                                            "service_id": 317, "action": "deactivate"}]
    profile["available_services"][0]["can_deactivate"] = False
    assert "buttons" not in collect_charge_evidence(profile, [request()], NOW).events[0]
