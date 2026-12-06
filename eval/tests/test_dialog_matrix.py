from collections import Counter
from decimal import Decimal

import pytest

from eval.dialog_matrix import Expect, cases, fixture
from eval.dialog_sweep import run, verify


def test_matrix_has_unique_scripts_and_all_profile_states():
    ids, scripts, suites = set(), set(), Counter()
    for cid, suite, keys, turns, expectations in cases():
        ids.add(cid)
        scripts.add(tuple(turns))
        suites[suite] += 1
        assert len(keys) == len(turns) == len(expectations)
        assert all(rule.answer for group in expectations for rule in group)
    assert len(ids) == len(scripts) == 10_000
    assert list(suites.values()) == [1000] * 10
    for i in range(10):
        for cooling in (True, False):
            fresh = fixture(i, cooling, refreshed=True)["profile"]["billing"]["balance"][0]["sum"]
            assert Decimal(fresh) == Decimal(740 + i) + Decimal(".37")


def test_verifier_rejects_misbound_rows_extra_money_and_actions():
    expected = [Expect("Абонплата 90,00 ₽.", rows=[("Абонплата", "90,00 ₽")])]
    cards = [{"type": "card", "title": "Данные номера", "rows": [{"label": "Баланс", "value": "90,00 ₽"}]}]
    message = {"type": "message", "text": "Итого 0,90 ₽.", "buttons": [{"kind": "service", "service_id": 1,
                                                                          "action": "deactivate"}]}
    assert set(verify(expected, [message, *cards], [], 1)) == {
        "row:Абонплата=90,00 ₽", "unexpected_amount", "service_actions",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["D03-018", "D04-014"], ids=["paid-subscriptions", "charge-deactivation"])
async def test_followup_preserves_card_details_and_actions(case_id, tmp_path):
    assert await run(tmp_path, case_id=case_id)
