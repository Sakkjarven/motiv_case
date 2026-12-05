"""Offline acceptance checks for BC-2; all fixtures are synthetic."""
import copy
import unittest
from decimal import Decimal

from agent.domain.billing import extract_billing, format_money, kopecks
from agent.domain.internet import (
    InternetCause as C, diagnose_internet, negative_balance_topup, subscription_topup,
)


def profile():
    return {
        "regional_restriction": False,
        "billing": {
            "balance": [{"sum": "120.00"}],
            "resourcePack": [{"unit_name": "Гб", "volume": "12.5"}],
            "services": {"service": [{"id": 1244, "is_blocked": False}],
                         "ownTariffService": []},
        },
        "roaming": {"tariff": {"constructor": {"abon": "313"}}},
        "available_services": [],
        "payment_limit": {"left_rub": "15000.00"},
    }


def add_service(p, sid, key="service", blocked=False):
    p["billing"]["services"][key].append({"id": sid, "is_blocked": blocked})


def offer(sid, price, active=False, **changes):
    result = dict(id=sid, price_rub=price, name="Тестовая услуга", period="разово",
                  conditions="Тестовые условия", is_active=active,
                  can_activate=not active, can_deactivate=active)
    result.update(changes)
    return result


class MoneyTests(unittest.TestCase):
    def test_exact_kopecks(self):
        for value, expected in [("313", 31300), ("0.29", 29), (0.29, 29),
                                ("-35.50", -3550), (Decimal("1.230"), 123)]:
            with self.subTest(value=value):
                self.assertEqual(kopecks(value), expected)

    def test_invalid_money_is_unknown(self):
        for value in [None, "", True, "NaN", float("inf"), "1.001", "12,30", {},
                      "1e999999999", "1e-999999999", 0.1 + 0.2]:
            with self.subTest(value=value):
                self.assertIsNone(kopecks(value))

    def test_formulas_and_format(self):
        self.assertEqual(subscription_topup(31300, 12000), 19301)
        self.assertEqual(negative_balance_topup(-3550), 4550)
        self.assertEqual(format_money(19301), "193,01 ₽")
        self.assertEqual(format_money(-1), "−0,01 ₽")
        with self.assertRaises(ValueError):
            negative_balance_topup(0)
        with self.assertRaises(TypeError):
            subscription_topup(313.0, 120)


class ExtractionTests(unittest.TestCase):
    def test_extreme_pack_exponents_are_unknown(self):
        for value in ["1e999999999", "1e-999999999"]:
            p = profile()
            p["billing"]["resourcePack"][0]["volume"] = value
            self.assertIsNone(extract_billing(p).internet_gb)

    def test_pack_sum_preserves_small_positive_remainder(self):
        p = profile()
        p["billing"]["resourcePack"] = [
            {"unit_name": "Гб", "volume": "1"},
            {"unit_name": "Гб", "volume": "0.00000000000000000000000000001"},
        ]
        self.assertEqual(extract_billing(p).internet_gb,
                         Decimal("1.00000000000000000000000000001"))

    def test_payment_limit_cannot_exceed_stand_cap(self):
        p = profile()
        p["payment_limit"]["left_rub"] = "15000.01"
        self.assertIsNone(extract_billing(p).payment_left_kopecks)

    def test_multiple_balances_and_packs(self):
        p = profile()
        p["billing"]["balance"] = [{"sum": "0.10"}, {"sum": "0.20"}, {"sum": "-0.01"}]
        p["billing"]["resourcePack"] = [
            {"unit_name": "Гб", "volume": "0.1"},
            {"unit_name": "Гб", "volume": "0.2"},
            {"unit_name": "Мин", "volume": 100},
        ]
        before = copy.deepcopy(p)
        facts = extract_billing(p)
        self.assertEqual(facts.balance_kopecks, 29)
        self.assertEqual(facts.internet_gb, Decimal("0.3"))
        self.assertEqual(p, before)

    def test_missing_does_not_become_zero(self):
        facts = extract_billing({})
        for key in ["balance_kopecks", "internet_gb", "subscription_kopecks",
                    "subscription_unpaid", "active_service_ids", "regional_restriction"]:
            self.assertIsNone(getattr(facts, key))

    def test_bad_balance_member_invalidates_sum(self):
        p = profile()
        p["billing"]["balance"].append({"sum": "invalid"})
        self.assertIsNone(extract_billing(p).balance_kopecks)

    def test_absent_gb_and_negative_volume_unknown(self):
        for packs in [[], [{"unit_name": "Мин", "volume": 0}],
                      [{"unit_name": "Гб", "volume": -1}]]:
            p = profile()
            p["billing"]["resourcePack"] = packs
            self.assertIsNone(extract_billing(p).internet_gb)

    def test_services_include_own_and_exclude_blocked(self):
        p = profile()
        add_service(p, 2208, "ownTariffService")
        add_service(p, 2027, blocked=True)
        self.assertEqual(extract_billing(p).active_service_ids, {1244, 2208})

    def test_missing_service_collection_is_unknown(self):
        p = profile()
        del p["billing"]["services"]["ownTariffService"]
        self.assertIsNone(extract_billing(p).active_service_ids)

    def test_documented_absent_status_is_normal(self):
        self.assertIs(extract_billing(profile()).subscription_unpaid, False)
        p = profile()
        p["roaming"]["status_id"] = None
        self.assertIsNone(extract_billing(p).subscription_unpaid)


class DiagnosisTests(unittest.TestCase):
    def test_partial_service_lists_preserve_positive_cooldown_evidence(self):
        for key, other, sid in [("service", "ownTariffService", 2207),
                                ("ownTariffService", "service", 2208)]:
            p = profile()
            add_service(p, sid, key)
            del p["billing"]["services"][other]
            p["billing"]["resourcePack"][0]["volume"] = 0
            with self.subTest(key=key):
                facts = extract_billing(p)
                self.assertIsNone(facts.active_service_ids)
                self.assertEqual(diagnose_internet(facts).cause, C.SIM_COOLDOWN)
                p["regional_restriction"] = True
                self.assertEqual(diagnose_internet(extract_billing(p)).cause, C.REGIONAL_RESTRICTION)
                p["regional_restriction"] = False
                p["billing"]["services"][key][-1]["is_blocked"] = True
                self.assertEqual(diagnose_internet(extract_billing(p)).missing, ("active_service_ids",))

    def test_unidentified_pack_cannot_trigger_payment_for_zero_gb(self):
        p = profile()
        p["roaming"]["status_id"] = 3
        packs = p["billing"]["resourcePack"]
        packs[0]["volume"] = 0
        packs.append({"unit_name": "МБ", "volume": 512})
        result = diagnose_internet(extract_billing(p))
        self.assertEqual(result.missing, ("internet_gb",))
        self.assertIsNone(result.payable_topup_kopecks)

    def test_pack_unit_case_and_spacing_do_not_change_total(self):
        p = profile()
        p["billing"]["resourcePack"] = [
            {"unit_name": "Гб", "volume": 0}, {"unit_name": " ГБ ", "volume": ".25"},
            {"unit_name": "Мин", "volume": 10}, {"unit_name": "SMS", "volume": 5},
        ]
        self.assertEqual(extract_billing(p).internet_gb, Decimal(".25"))

    def test_priority_for_every_pair_of_causes(self):
        def enable(p, cause):
            if cause == 1:
                p["regional_restriction"] = True
            elif cause == 2:
                add_service(p, 2207)
            elif cause in (3, 4):
                p["billing"]["resourcePack"][0]["volume"] = 0
                if cause == 3:
                    p["roaming"]["status_id"] = 3
            elif cause == 5:
                p["billing"]["balance"][0]["sum"] = -50
            elif cause == 6:
                p["billing"]["services"]["service"] = [
                    row for row in p["billing"]["services"]["service"] if row["id"] != 1244]
            elif cause == 7:
                add_service(p, 2027)

        for earlier in range(1, 8):
            for later in range(earlier + 1, 9):
                p = profile()
                enable(p, later)
                enable(p, earlier)
                with self.subTest(earlier=earlier, later=later):
                    self.assertEqual(diagnose_internet(extract_billing(p)).cause, earlier)

    def test_eight_causes(self):
        for expected in C:
            p = profile()
            if expected == C.REGIONAL_RESTRICTION:
                p["regional_restriction"] = True
            elif expected == C.SIM_COOLDOWN:
                add_service(p, 2207)
            elif expected in [C.SUBSCRIPTION_UNPAID, C.PACK_EXHAUSTED]:
                p["billing"]["resourcePack"][0]["volume"] = 0
                if expected == C.SUBSCRIPTION_UNPAID:
                    p["roaming"]["status_id"] = 3
            elif expected == C.NEGATIVE_BALANCE:
                p["billing"]["balance"][0]["sum"] = "-35.50"
            elif expected == C.MOBILE_INTERNET_MISSING:
                p["billing"]["services"]["service"] = []
            elif expected == C.ACCESSIBLE_INTERNET:
                add_service(p, 2027)
            with self.subTest(cause=expected):
                result = diagnose_internet(extract_billing(p))
                self.assertEqual(result.cause, expected)
                if expected == C.SUBSCRIPTION_UNPAID:
                    self.assertEqual(result.payable_topup_kopecks, 19301)
                if expected == C.NEGATIVE_BALANCE:
                    self.assertEqual(result.payable_topup_kopecks, 4550)

    def test_competing_causes(self):
        p = profile()
        p["billing"]["resourcePack"][0]["volume"] = 0
        add_service(p, 2208)
        self.assertEqual(diagnose_internet(extract_billing(p)).cause, C.SIM_COOLDOWN)
        p["regional_restriction"] = True
        self.assertEqual(diagnose_internet(extract_billing(p)).cause, C.REGIONAL_RESTRICTION)
        p = profile()
        p["billing"]["services"]["service"] = []
        p["billing"]["balance"][0]["sum"] = "-87.50"
        result = diagnose_internet(extract_billing(p))
        self.assertEqual(result.cause, C.NEGATIVE_BALANCE)
        self.assertEqual(result.payable_topup_kopecks, 9750)

    def test_missing_earlier_check_blocks_later_result(self):
        p = profile()
        del p["regional_restriction"]
        p["billing"]["balance"][0]["sum"] = -50
        result = diagnose_internet(extract_billing(p))
        self.assertIsNone(result.cause)
        self.assertEqual(result.missing, ("regional_restriction",))

    def test_missing_subscription_blocks_payment_not_known_cause(self):
        p = profile()
        p["billing"]["resourcePack"][0]["volume"] = 0
        p["roaming"] = {"status_id": 3}
        result = diagnose_internet(extract_billing(p))
        self.assertEqual(result.cause, C.SUBSCRIPTION_UNPAID)
        self.assertEqual(result.missing, ("subscription_kopecks",))
        self.assertIsNone(result.payable_topup_kopecks)

    def test_payment_limit_not_clamped(self):
        p = profile()
        p["billing"]["balance"][0]["sum"] = -50
        for limit, blocker in [("59.99", "payment_limit_exceeded"),
                               (None, "payment_limit_unknown"), ("60", None)]:
            p["payment_limit"]["left_rub"] = limit
            result = diagnose_internet(extract_billing(p))
            self.assertEqual(result.calculated_topup_kopecks, 6000)
            self.assertEqual(result.payment_blocker, blocker)
            self.assertEqual(result.payable_topup_kopecks, None if blocker else 6000)

    def test_api_minimum_and_inconsistent_balance(self):
        p = profile()
        p["billing"]["resourcePack"][0]["volume"] = 0
        p["roaming"]["status_id"] = 3
        p["billing"]["balance"][0]["sum"] = 313
        result = diagnose_internet(extract_billing(p))
        self.assertEqual(result.calculated_topup_kopecks, 1)
        self.assertEqual(result.payable_topup_kopecks, 100)
        p["billing"]["balance"][0]["sum"] = 314
        result = diagnose_internet(extract_billing(p))
        self.assertEqual(result.payment_blocker, "inconsistent_billing")
        self.assertIsNone(result.payable_topup_kopecks)

    def test_offers_use_actual_price_and_permissions(self):
        p = profile()
        p["billing"]["resourcePack"][0]["volume"] = 0
        p["billing"]["balance"][0]["sum"] = 500
        p["available_services"] = [offer(1740, "231.25"), offer(1249, "313")]
        result = diagnose_internet(extract_billing(p))
        self.assertEqual([x.offer.price_kopecks for x in result.services], [23125, 31300])
        p["available_services"][0]["can_activate"] = False
        p["billing"]["balance"][0]["sum"] = 250
        self.assertEqual(diagnose_internet(extract_billing(p)).services, ())

    def test_duplicate_or_invalid_offer_not_proposed(self):
        p = profile()
        p["billing"]["resourcePack"][0]["volume"] = 0
        p["billing"]["balance"][0]["sum"] = 500
        p["available_services"] = [offer(1740, 230), offer(1740, 231), offer(1249, "NaN")]
        self.assertEqual(diagnose_internet(extract_billing(p)).services, ())

    def test_contradictory_catalog_does_not_reactivate_existing_service(self):
        p = profile()
        p["billing"]["resourcePack"][0]["volume"] = 0
        p["billing"]["balance"][0]["sum"] = 500
        add_service(p, 1740)
        p["available_services"] = [offer(1740, 230)]
        self.assertEqual(diagnose_internet(extract_billing(p)).services, ())

    def test_disconnect_only_allowed_active_service(self):
        p = profile()
        add_service(p, 2027)
        p["available_services"] = [offer(2027, 0, active=True)]
        result = diagnose_internet(extract_billing(p))
        self.assertEqual(result.services[0].action, "deactivate")
        p["available_services"][0]["can_deactivate"] = False
        self.assertEqual(diagnose_internet(extract_billing(p)).services, ())


if __name__ == "__main__":
    unittest.main()
