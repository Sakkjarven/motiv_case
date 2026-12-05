"""SIM cooldown combined with an exhausted package and service confirmation."""

from datetime import datetime, timezone

import pytest

from agent.chat_evidence import collect_evidence
from agent.dialog_contracts import Slots, TopicRequest, TurnContext, Understanding
from agent.evidence_profile import collect_profile_evidence
from agent.intent_classifier import Intent
from test_billing_domain import add_service, offer, profile


NOW = datetime(2026, 12, 5, 19, 15, tzinfo=timezone.utc)
EMPTY_SLOTS = dict(destination=None, charge_ordinal=None, day=None, symptom=None,
                   aspect=None, service_name=None, step_result=None)


def request(topic, *, intent=None, refers_to=None, needs_articles=False, **slots):
    return TopicRequest(topic=topic, intent=intent, refers_to=refers_to, needs_articles=needs_articles,
                        slots=Slots(**(EMPTY_SLOTS | slots)))


def turn(*requests, act="new_request"):
    return Understanding(scope="motiv", act=act, requests=list(requests))


class Stand:
    def __init__(self, profile=None, articles=()):
        self.profile = profile
        self.articles = list(articles)
        self.profile_reads = 0
        self.kb_queries = []

    async def read_profile(self):
        self.profile_reads += 1
        return self.profile

    async def search_evidence_kb(self, query):
        self.kb_queries.append(query)
        return list(self.articles)


def buttons(result, kind):
    return [button for event in result.events for button in event.get("buttons", ())
            if button.get("kind") == kind]


def cards(result):
    return [event for event in result.events if event.get("type") == "card"]


def cooled_exhausted_profile():
    snapshot = profile()
    add_service(snapshot, 2208)
    snapshot["billing"]["resourcePack"][0]["volume"] = 0
    snapshot["billing"]["balance"][0]["sum"] = "540.00"
    snapshot["roaming"]["charge_date"] = "2026-12-20"
    snapshot["available_services"] = [
        offer(1740, 230, name="Пакет интернета 3 ГБ",
              conditions="3 ГБ добавляются к остатку до следующего списания абонплаты."),
        offer(1249, 450, name="Досрочная перезагрузка тарифа",
              conditions="Списывается абонплата, пакеты минут, SMS и ГБ обновляются."),
    ]
    return snapshot


@pytest.mark.parametrize("balance", ["540.00", "120.00"])
@pytest.mark.asyncio
async def test_cooling_with_exhausted_package_still_offers_package_and_reload(balance):
    snapshot = cooled_exhausted_profile()
    snapshot["billing"]["balance"][0]["sum"] = balance
    stand = Stand(snapshot)
    result = await collect_evidence(
        turn(request("internet", intent=Intent.PACKAGE_LIMIT, package_exhausted=True)),
        TurnContext(), stand=stand, now=NOW,
    )

    actions = buttons(result, "service")
    assert {(button["service_id"], button["action"]) for button in actions} == {
        (1740, "activate"), (1249, "activate"),
    }
    assert {button["label"] for button in actions} == {
        "Подключить «Пакет интернета 3 ГБ»", "Подключить «Досрочная перезагрузка тарифа»",
    }
    assert {fact.display_value for fact in result.facts if fact.kind == "service_price"} == {
        "230,00 ₽", "450,00 ₽",
    }
    assert any(fact.id == "internet_gb" and fact.display_value == "0 ГБ" for fact in result.facts)
    assert result.next_step is not None and result.next_step.pending_kind == "sim_cooldown"
    assert "не снимут охлаждение" in result.next_step.guidance
    assert "SMS" in result.next_step.guidance

    card = next(event for event in cards(result) if event["title"] == "Проверка интернета")
    values = {row["value"] for row in card["rows"]}
    assert {"230,00 ₽", "450,00 ₽", "0 ГБ"} <= values
    assert any("3 ГБ добавляются" in value for value in values)
    assert {(button["service_id"], button["action"]) for button in card["buttons"]} == {
        (1740, "activate"), (1249, "activate"),
    }


@pytest.mark.asyncio
async def test_cooling_package_purchase_question_offers_confirmed_services():
    result = await collect_evidence(
        turn(request("internet", intent=Intent.INTERNET_DOWN, cooldown_check="package_purchase")),
        TurnContext(), stand=Stand(cooled_exhausted_profile()), now=NOW,
    )

    assert {button["service_id"] for button in buttons(result, "service")} == {1740, 1249}
    assert result.next_step is not None and result.next_step.pending_kind == "sim_cooldown"
    assert "Покупка пакета не снимает охлаждение" in result.next_step.guidance
    assert "вручную" in result.next_step.guidance
    assert "SMS" in result.next_step.guidance


@pytest.mark.asyncio
async def test_cooling_without_confirmed_packages_gives_one_honest_next_step():
    snapshot = cooled_exhausted_profile()
    snapshot["available_services"] = []
    result = await collect_evidence(
        turn(request("internet", intent=Intent.PACKAGE_LIMIT, package_exhausted=True)),
        TurnContext(), stand=Stand(snapshot), now=NOW,
    )

    assert not buttons(result, "service")
    assert result.next_step is not None and result.next_step.pending_kind == "sim_cooldown"
    assert "не подтверждены" in result.next_step.guidance
    assert "SMS" in result.next_step.guidance


def test_service_activation_returns_addressed_card_with_manual_confirmation():
    snapshot = profile()
    snapshot["available_services"] = [
        offer(1740, 230, name="Пакет интернета 3 ГБ",
              conditions="3 ГБ добавляются к остатку до следующего списания абонплаты."),
    ]
    result = collect_profile_evidence(
        request("services", intent=Intent.ACTIVATE_SERVICE, service_name="пакет интернета"),
        TurnContext(), profile=snapshot, now=NOW,
    )

    assert buttons(result, "service") == [
        {"kind": "service", "label": "Подключить", "service_id": 1740, "action": "activate"},
    ]
    assert result.next_step is not None and result.next_step.kind == "offer_service"
    card = next(event for event in cards(result))
    assert card["title"] == "Подключение услуги «Пакет интернета 3 ГБ»"
    assert {"label": "Стоимость", "value": "230 ₽, разово"} in card["rows"]
    assert {"label": "Условия", "value": "3 ГБ добавляются к остатку до следующего списания абонплаты. Подтверждение вручную."} in card["rows"]
    assert {"label": "Действие", "value": "Подключение с подтверждением"} in card["rows"]
    # The prose carries the exact kopeck price; the card uses a distinct compact value,
    # so a repeated activation card is not suppressed as an already-mentioned row.
    assert "230,00 ₽" not in str(card["rows"])


@pytest.mark.asyncio
async def test_missing_tethering_instruction_is_one_phrase_plus_apn_step():
    result = await collect_evidence(
        turn(request("device", device_topic="tethering")),
        TurnContext(), stand=Stand(profile=None), now=NOW,
    )

    assert result.next_step is not None
    assert result.next_step.kind == "ask" and result.next_step.pending_kind == "apn_result"
    assert "APN" in result.next_step.guidance
    messages = [event["text"] for event in result.events if event.get("type") == "message"]
    assert messages == ["Проверенной инструкции по настройке раздачи сейчас нет."]
    assert "Подтверждённая инструкция" not in result.model_dump_json()
    assert buttons(result, "reply") == [
        {"kind": "reply", "label": "Позвать оператора", "text": "Соедините с оператором"},
    ]
