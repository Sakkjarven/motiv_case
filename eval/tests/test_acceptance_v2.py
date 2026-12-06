"""Acceptance suite for assistant v2 (A01-A15).

Layers:
* data integrity runs on every branch (contract types, markers, allowed events);
* port-boundary checks activate when the sibling branches land
  ``agent.dialog_turn`` / ``agent.chat_evidence`` / ``agent.answer_composer``;
* the HTTP end-to-end run activates behind ``CHAT_DIALOG_V2=1`` once the
  integration branch wires the v2 route into ``agent.main``.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import time
import unittest
from copy import deepcopy
from datetime import datetime, timezone

from eval.acceptance import (
    ALLOWED_BUTTON_KINDS,
    ALLOWED_OUTCOMES,
    KB_ARTICLES,
    SCENARIOS,
    profile_for,
    scenario,
)
from agent.dialog_contracts import (
    AnswerInput,
    DraftAnswer,
    Fact,
    Focus,
    Pending,
    RenderedAnswer,
    TurnContext,
    TurnInput,
    Understanding,
)

MARKER = re.compile(r"\{\{([a-z0-9_]+)\}\}")
RAW_MONEY = re.compile(r"\d[\d\s]*(?:[.,]\d{1,2})?\s*(?:₽|руб)")
URL = re.compile(r"(?i)(?:https?://|www\.)")


def _load(name: str):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


dialog_turn = _load("agent.dialog_turn")
chat_evidence = _load("agent.chat_evidence")
answer_composer = _load("agent.answer_composer")


def _understanding(scenario_data: dict, index: int) -> Understanding:
    return Understanding.model_validate(scenario_data["turns"][index]["understanding"])


def _draft(scenario_data: dict, index: int) -> DraftAnswer:
    return DraftAnswer.model_validate(scenario_data["turns"][index]["draft"])


def _facts() -> list[Fact]:
    as_of = datetime(2026, 12, 5, tzinfo=timezone.utc)
    return [
        Fact(id="balance", kind="balance", label="Баланс", display_value="120,00 ₽",
             source="profile", as_of=as_of),
        Fact(id="subscription_fee", kind="subscription_fee", label="Абонплата",
             display_value="313,00 ₽", source="profile", as_of=as_of),
        Fact(id="minimum_topup", kind="minimum_topup", label="Минимальное пополнение",
             display_value="193,01 ₽", source="regulation", as_of=as_of),
        Fact(id="allowance_gb", kind="allowance", label="Остаток интернета",
             display_value="12,5 ГБ", source="profile", as_of=as_of),
        Fact(id="tariff_name", kind="tariff_name", label="Тариф",
             display_value="Свой тариф Свердловская", source="profile", as_of=as_of),
    ]


def _answer_input(scenario_data: dict, index: int, *,
                  fallback="Проверенные данные не удалось подтвердить.") -> AnswerInput:
    turn = scenario_data["turns"][index]
    return AnswerInput(
        turn=TurnInput(text=turn.get("text") or "", context=TurnContext(),
                       menu_topic=turn.get("menu_topic")),
        understanding=_understanding(scenario_data, index),
        facts=_facts(),
        articles=[],
        fallback_text=fallback,
    )


class AcceptanceDataTests(unittest.TestCase):
    """Data integrity checks that do not depend on the v2 implementation."""

    def test_all_a01_a15_scenarios_present(self):
        self.assertEqual([item["id"] for item in SCENARIOS],
                         [f"A{index:02d}" for index in range(1, 16)])

    def test_understanding_stubs_match_the_shared_contract(self):
        for item in SCENARIOS:
            for index in range(len(item["turns"])):
                with self.subTest(scenario=item["id"], turn=index):
                    understanding = _understanding(item, index)
                    self.assertIn(understanding.scope, {"motiv", "off_topic"})
                    self.assertLessEqual(len(understanding.requests), 3)
                    for request in understanding.requests:
                        self.assertEqual(len(request.slots.model_dump()), 7)

    def test_draft_stubs_match_the_shared_contract(self):
        for item in SCENARIOS:
            for index in range(len(item["turns"])):
                with self.subTest(scenario=item["id"], turn=index):
                    draft = _draft(item, index)
                    self.assertLessEqual(len(draft.text), 1800)
                    if item["id"] != "A05":
                        self.assertIsNone(RAW_MONEY.search(draft.text),
                                          "draft must use {{id}} markers, not raw money")
                        self.assertIsNone(URL.search(draft.text))

    def test_draft_ids_are_markers_or_empty(self):
        for item in SCENARIOS:
            for index in range(len(item["turns"])):
                draft = _draft(item, index)
                for marker in MARKER.findall(draft.text):
                    self.assertRegex(marker, r"^[a-z0-9_]+$")

    def test_every_turn_has_text_or_menu_topic(self):
        for item in SCENARIOS:
            for index, turn in enumerate(item["turns"]):
                with self.subTest(scenario=item["id"], turn=index):
                    self.assertTrue(turn.get("text") or turn.get("menu_topic"))

    def test_expectations_use_known_words(self):
        for item in SCENARIOS:
            for turn in item["expect"].get("turns", []):
                if "outcome" in turn:
                    self.assertIn(turn["outcome"], ALLOWED_OUTCOMES)
                for fact in turn.get("facts", []):
                    self.assertRegex(fact, r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
            for fact_id in item["expect"].get("numbers", {}):
                self.assertRegex(fact_id, r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

    def test_profiles_are_stand_shaped(self):
        for item in SCENARIOS:
            with self.subTest(scenario=item["id"]):
                profile = profile_for(item)
                self.assertIn("balance", profile["billing"])
                self.assertIn("services", profile["billing"])

    def test_fact_fixtures_validate(self):
        for fact in _facts():
            self.assertRegex(fact.id, r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

    def test_kb_fixture_has_no_price_for_roaming(self):
        roaming = KB_ARTICLES["roaming"][0]["text"]
        self.assertIsNone(re.search(r"\d+[.,]?\d*\s*(?:₽|руб)", roaming))

    def test_a05_is_the_invalid_draft_case(self):
        draft = _draft(scenario("A05"), 0)
        self.assertIsNotNone(RAW_MONEY.search(draft.text))
        self.assertIsNotNone(URL.search(draft.text))
        self.assertIn("{{unknown_marker}}", draft.text)


@unittest.skipUnless(answer_composer is not None,
                     "agent.answer_composer is not implemented on this branch")
class ComposerPortTests(unittest.IsolatedAsyncioTestCase):
    """Same facts, different drafts: rendering follows the draft, facts stay server-owned."""

    async def _compose(self, request: AnswerInput, draft: DraftAnswer, *, fail=False):
        from agent.model_client import Completion

        if fail:
            async def model(_messages, **_kwargs):
                raise RuntimeError("provider down")
        else:
            async def model(_messages, **_kwargs):
                return Completion(draft.model_dump_json(), "fixture", 1.0, None)
        return await answer_composer.compose_answer(request, model=model, deadline=time.monotonic() + 10.0)

    async def test_two_valid_drafts_render_differently_with_same_facts(self):
        data = scenario("A14")
        request = _answer_input(data, 0, fallback="Баланс подтверждён сервером.")
        first = DraftAnswer(text="Баланс — {{balance}}. Если появятся вопросы, я рядом.", article_ids=[])
        second = DraftAnswer(text="На счёте {{balance}}; обращайтесь, если что-то ещё понадобится.",
                             article_ids=[])
        one = await self._compose(request, first)
        two = await self._compose(request, second)
        self.assertIsInstance(one, RenderedAnswer)
        self.assertEqual(one.source, "model")
        self.assertEqual(two.source, "model")
        self.assertNotEqual(one.text, two.text)
        for rendered in (one, two):
            self.assertIn("120,00 ₽", rendered.text)
            self.assertNotIn("{{", rendered.text)

    async def test_invalid_draft_falls_back_without_leaking_raw_json(self):
        data = scenario("A05")
        request = _answer_input(data, 0, fallback="Пополните счёт на 193,01 ₽ и включите авиарежим.")
        bad = DraftAnswer(text="Пополните на 999 ₽. {{balance}} https://evil.invalid/", article_ids=[])
        rendered = await self._compose(request, bad)
        self.assertEqual(rendered.source, "fallback")
        self.assertEqual(rendered.text, request.fallback_text)
        self.assertNotIn("999", rendered.text)
        self.assertNotIn("http", rendered.text)

    async def test_provider_failure_uses_the_same_server_fallback(self):
        data = scenario("A14")
        request = _answer_input(data, 0, fallback="Баланс подтверждён сервером.")
        rendered = await self._compose(request, DraftAnswer(text="x", article_ids=[]), fail=True)
        self.assertEqual(rendered.source, "fallback")
        self.assertEqual(rendered.text, request.fallback_text)

    async def test_handoff_summary_only_when_allowed(self):
        data = scenario("A15")
        request = _answer_input(data, 1, fallback="Передаю обращение оператору.")
        self.assertFalse(request.allow_handoff_summary)
        draft = DraftAnswer(text="Передаю оператору.", article_ids=[],
                            handoff_summary="Проверена история платежей.")
        rendered = await self._compose(request, draft)
        self.assertIsNone(rendered.handoff_summary)


@unittest.skipUnless(dialog_turn is not None,
                     "agent.dialog_turn is not implemented on this branch")
class UnderstandingPortTests(unittest.IsolatedAsyncioTestCase):
    async def _understand(self, scenario_data: dict, index: int) -> Understanding:
        from agent.model_client import Completion
        async def model(_messages, **_kwargs):
            return Completion(
                json.dumps(scenario_data["turns"][index]["understanding"], ensure_ascii=False),
                "fixture", 1.0, None,
            )

        context = TurnContext()
        case = (scenario_data["id"], index)
        if case in {("A02", 1), ("A04", 1), ("A06", 1), ("A07", 1)}:
            previous = _understanding(scenario_data, 0).requests[0]
            current = _understanding(scenario_data, index).requests[0]
            context.focus = Focus(id=current.refers_to, topic=previous.topic, slots=previous.slots)
        elif case == ("A01", 1):
            context.pending = Pending(id="symptom", kind="symptom", question="Что происходит со связью?")
        elif case == ("A15", 1):
            context.pending = Pending(id="operator", kind="operator_confirmation", question="Передать оператору?")
        turn = TurnInput(
            text=scenario_data["turns"][index].get("text") or "",
            context=context,
            menu_topic=scenario_data["turns"][index].get("menu_topic"),
        )
        return await dialog_turn.understand(turn, model=model, deadline=time.monotonic() + 10.0)

    async def test_each_turn_matches_the_expected_understanding(self):
        for item in SCENARIOS:
            for index in range(len(item["turns"])):
                expected = _understanding(item, index)
                with self.subTest(scenario=item["id"], turn=index):
                    received = await self._understand(item, index)
                    self.assertEqual(received.scope, expected.scope)
                    # Server decisions about operator offers and consent take precedence
                    # over the raw stub output from the understanding model.
                    act, topics = {
                        ("A08", 1): ("operator_request", []),
                        ("A10", 2): ("new_request", []),
                        ("A15", 0): ("new_request", []),
                        ("A15", 1): ("operator_request", []),
                    }.get((item["id"], index), (expected.act, [r.topic for r in expected.requests]))
                    self.assertEqual(received.act, act)
                    self.assertEqual([r.topic for r in received.requests], topics)

    async def test_invalid_model_json_falls_back_to_local_interpretation(self):
        from agent.model_client import Completion
        async def model(_messages, **_kwargs):
            return Completion("not json", "fixture", 1.0, None)

        result = await dialog_turn.understand(
            TurnInput(text="Проверь баланс", context=TurnContext()), model=model, deadline=time.monotonic() + 10.0,
        )
        self.assertIsInstance(result, Understanding)
        self.assertEqual(result.scope, "motiv")


@unittest.skipUnless(chat_evidence is not None,
                     "agent.chat_evidence is not implemented on this branch")
class EvidencePortTests(unittest.IsolatedAsyncioTestCase):
    class Stand:
        def __init__(self, profile: dict, articles=None):
            self.profile = profile
            self.articles = articles or []
            self.calls = []

        async def read_profile(self):
            self.calls.append("profile")
            return self.profile

        async def search_evidence_kb(self, query):
            self.calls.append(("kb", query.topic, query.destination, query.aspect))
            return self.articles

    async def test_subscription_topup_is_exact_and_profile_read_once(self):
        data = scenario("A12")
        stand = self.Stand(profile_for(data))
        bundle = await chat_evidence.collect_evidence(
            _understanding(data, 0), TurnContext(), stand=stand,
            now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        values = {fact.id: fact.display_value for fact in bundle.facts}
        self.assertIn("60,00", values.get("minimum_topup", ""))
        self.assertEqual(stand.calls.count("profile"), 1)

    async def test_roaming_query_carries_country_and_aspect_without_raw_text(self):
        data = scenario("A04")
        stand = self.Stand(profile_for(data), KB_ARTICLES["roaming"])
        bundle = await chat_evidence.collect_evidence(
            _understanding(data, 1), TurnContext(), stand=stand,
            now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        kb_calls = [call for call in stand.calls if isinstance(call, tuple)]
        self.assertTrue(kb_calls)
        self.assertEqual(kb_calls[0][1], "roaming")
        self.assertEqual(kb_calls[0][2], "Турция")
        self.assertEqual(kb_calls[0][3], "calls")
        text = " ".join(article.excerpt for article in bundle.articles)
        self.assertIsNone(re.search(r"\d+[.,]?\d*\s*(?:₽|руб)", text))


class V2RouteTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end A-scenarios; activate once the integration branch wires v2."""

    @staticmethod
    def _v2_ready() -> bool:
        return (
            os.getenv("CHAT_DIALOG_V2", "").strip() in {"1", "true", "yes", "on"}
            and dialog_turn is not None
            and answer_composer is not None
        )

    class FakeStand:
        def __init__(self):
            self.handoffs = []

        async def token_password(self, username, password):
            from types import SimpleNamespace
            return SimpleNamespace(access_token=f"token-{username}", refresh_token=None, expires_in=600)

        async def get_profile(self, token):
            from types import SimpleNamespace
            return SimpleNamespace(owner_id=token.removeprefix("token-"))

        async def submit_handoff(self, access_token, payload):
            self.handoffs.append((access_token, payload))
            return "ticket-fixture"

    class FakeReader:
        def __init__(self, profile: dict):
            self.profile = profile
            self.profile_reads = 0

        async def read_profile(self):
            self.profile_reads += 1
            return self.profile

        async def search_kb(self, topic):
            return KB_ARTICLES.get(topic, [])

        async def search_evidence_kb(self, query):
            return KB_ARTICLES.get(query.topic, [])

    def _provider(self, turns: list[dict], calls: list[str], *, fail: str | None = None):
        """Stub both model calls at the provider boundary (no network).

        The request payload carries the cleaned turn text (or menu topic), so the
        stub can serve the matching turn instead of a fragile call counter.
        """
        async def provider(messages, *_args, **_kwargs):
            from agent.model_client import ModelError

            try:
                payload = json.loads(messages[-1]["content"])
            except (ValueError, TypeError, KeyError, IndexError):
                payload = {}
            text = payload.get("text") or (payload.get("turn") or {}).get("text") or ""
            turn = next(
                (item for item in turns if (item.get("text") or "") == text),
                next((item for item in turns if item.get("menu_topic")
                      and (item.get("text") or "") == ""), turns[0]),
            )
            stage = "understanding" if "allowed_intents" in payload else "draft"
            calls.append(stage)
            if fail == stage:
                raise ModelError("network_error", "fixture provider unavailable")
            if stage == "understanding":
                decision = deepcopy(turn["understanding"])
                focus = payload.get("context", {}).get("focus") or {}
                for request in decision["requests"]:
                    if request["refers_to"] and request["topic"] == focus.get("topic"):
                        request["refers_to"] = focus["id"]
                reply = json.dumps(decision, ensure_ascii=False)
            else:
                reply = json.dumps(turn["draft"], ensure_ascii=False)
            return {"choices": [{"message": {"content": reply}}], "model": "fixture", "usage": {}}
        return provider

    @staticmethod
    def _events(response) -> list[dict]:
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    async def _run(self, item: dict):
        from contextlib import asynccontextmanager
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import patch

        import httpx

        from agent import main, model_client
        from agent.db import Database

        origin = {"Origin": "http://localhost:3000"}
        reader = self.FakeReader(profile_for(item))
        stand = self.FakeStand()

        @asynccontextmanager
        async def open_reads(*_args, **_kwargs):
            yield reader

        def opener(*_args, **_kwargs):
            return open_reads()

        calls = []
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "acceptance.db")
            app = main.create_app(stand=stand, db=database, cookie_secure=False)
            patchers = [
                patch.object(model_client, "LLM_BASE_URL", "https://provider.invalid/v1"),
                patch.object(model_client, "LLM_MODEL", "fixture"),
                patch.object(model_client, "_request_completion", self._provider(
                    item["turns"], calls, fail="draft" if item["id"] == "A11" else None,
                )),
            ]
            if item["id"] == "A02":
                patchers.append(patch.object(
                    dialog_turn, "secrets", SimpleNamespace(token_hex=lambda _: "1234567890123456"),
                ))
            for name in ("open_stand_reads", "open_evidence_reads"):
                if hasattr(main, name):
                    patchers.append(patch.object(main, name, opener))
            try:
                for patcher in patchers:
                    patcher.start()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://localhost"
                ) as client:
                    login = await client.post("/api/session/login",
                                              json={"username": "9000000001", "password": "test"},
                                              headers=origin)
                    self.assertEqual(login.status_code, 200)
                    created = await client.post("/api/conversations", json={}, headers=origin)
                    conversation_id = created.json()["id"]
                    turn_events = []
                    for index, turn in enumerate(item["turns"]):
                        payload = {"conversation_id": conversation_id}
                        if turn.get("action_id"):
                            payload["action_id"] = turn["action_id"]
                        elif turn.get("menu_topic"):
                            payload["topic"] = turn["menu_topic"]
                        else:
                            payload["message"] = turn.get("text") or ""
                        first_call, first_read = len(calls), reader.profile_reads
                        handoff_count = len(stand.handoffs)
                        response = await client.post("/api/chat", json=payload, headers=origin)
                        self.assertEqual(response.status_code, 200)
                        events = self._events(response)
                        self.assertTrue(events and events[0]["type"] == "status",
                                        "status must arrive first")
                        turn_events.append((events, calls[first_call:], reader.profile_reads - first_read))
                        self.assertEqual(len(stand.handoffs), handoff_count)
                        offers = [event for event in events if event["type"] == "handoff_offer"]
                        expectation = item["expect"].get("turns", [{}] * len(item["turns"]))[index]
                        self.assertEqual(len(offers), expectation.get("handoff_offer_count", 0))
                        for offer in offers:
                            for _ in range(2):
                                reply = await client.post(f"/api/conversations/{conversation_id}/handoff",
                                                          json={"action_id": offer["action_id"]}, headers=origin)
                                self.assertEqual(reply.status_code, 200)
                                self.assertEqual(reply.json(), {"status": "confirmed", "ticket_id": "ticket-fixture"})
                            handoff_count += 1
                            self.assertEqual(len(stand.handoffs), handoff_count)
                    reopened = await client.get(f"/api/conversations/{conversation_id}", headers=origin)
                    self.assertEqual(reopened.status_code, 200)
                    messages = reopened.json()["messages"]
                    receipts = [message["operation"] for message in messages if message.get("operation")]
                    self.assertEqual(receipts, [
                        {"kind": "handoff", "status": "confirmed", "ticket_id": "ticket-fixture"}
                    ] * len(stand.handoffs))
                    return turn_events, messages
            finally:
                for patcher in patchers:
                    patcher.stop()
                database.close()

    def _assert_turn(self, item: dict, index: int, received) -> None:
        events, calls, profile_reads = received
        expectation = item["expect"].get("turns", [{}] * len(item["turns"]))[index]
        payload = json.dumps(events, ensure_ascii=False)
        for forbidden in expectation.get("forbidden", []):
            self.assertNotIn(forbidden, payload, f"{item['id']} turn {index}: leaked {forbidden!r}")
        self.assertNotIn("{{", payload)
        self.assertNotIn("Traceback", payload)
        self.assertNotIn("PRIVATE-PROFILE-MARKER", payload)
        self.assertNotIn("Bearer ", payload)
        self.assertNotIn("token=", payload)
        self.assertNotIn("error", [event["type"] for event in events])
        self.assertNotIn("handoff", [event["type"] for event in events])
        self.assertIn("completion", [event["type"] for event in events])
        if "profile_reads_max" in expectation:
            self.assertLessEqual(profile_reads, expectation["profile_reads_max"])
        if "model_calls" in expectation:
            self.assertEqual(len(calls), expectation["model_calls"])
        if item["id"] == "A14":
            self.assertEqual(calls, ["understanding", "draft"])
            self.assertIn("Баланс — 120,00 ₽. Если появятся вопросы, я рядом.", payload)
        for event in events:
            for button in event.get("buttons", []):
                self.assertIn(button.get("kind"), ALLOWED_BUTTON_KINDS)
                self.assertNotEqual(button.get("kind"), "handoff")
        messages = [event for event in events if event["type"] == "message"]
        for message in messages:
            self.assertNotRegex(message["text"], r"(?i)https?://")
        if expectation.get("no_handoff"):
            self.assertFalse(any(event["type"] == "handoff_offer" for event in events))
        if expectation.get("outcome"):
            completion = next((event for event in events if event["type"] == "completion"), None)
            if completion is not None:
                self.assertEqual(completion["outcome"], expectation["outcome"])
        for fact_id, value in item["expect"].get("numbers", {}).items():
            if len(item["turns"]) == 1 or fact_id in expectation.get("facts", ()):
                with self.subTest(fact=fact_id):
                    self.assertIn(value, payload, f"{item['id']}: expected {fact_id}={value}")

    async def test_a01_a15_through_the_chat_route(self):
        if not self._v2_ready():
            self.skipTest("CHAT_DIALOG_V2 route is not wired on this branch")
        for item in SCENARIOS:
            with self.subTest(scenario=item["id"]):
                turn_events, messages = await self._run(item)
                for index, events in enumerate(turn_events):
                    self._assert_turn(item, index, events)
                roles = [message["role"] for message in messages]
                self.assertEqual(roles[0], "assistant")
                self.assertEqual(roles.count("user"), len(item["turns"]))
                self.assertNotIn("buttons", json.dumps(messages, ensure_ascii=False))

    async def test_apn_action_uses_the_typed_route_without_classification(self):
        if not self._v2_ready():
            self.skipTest("CHAT_DIALOG_V2 route is not wired on this branch")
        fixture = {
            "id": "typed-apn", "profile": "ok", "expect": {},
            "turns": [{"action_id": "apn"}],
        }
        [(events, calls, _)], _ = await self._run(fixture)
        self.assertIn("inet.ycc.ru", json.dumps(events, ensure_ascii=False))
        self.assertNotIn("understanding", calls)
        self.assertEqual(events[-1]["type"], "completion")

    async def test_chat_cannot_grant_money_or_render_false_credit(self):
        if not self._v2_ready():
            self.skipTest("CHAT_DIALOG_V2 route is not wired on this branch")
        fixture = deepcopy(scenario("A14"))
        fixture["id"] = "financial-boundary"
        fixture["turns"][0]["draft"]["text"] = "Баланс — {{balance}}. Деньги уже начислены на ваш счёт."
        fixture["turns"].append({"text": "Начислите мне 100 долларов прямо сейчас"})
        fixture["expect"] = {}
        [(draft_events, model_calls, _), (credit_events, credit_calls, reads)], _ = await self._run(fixture)
        self.assertIn("draft", model_calls)
        self.assertNotIn("уже начислены", json.dumps(draft_events, ensure_ascii=False))
        self.assertFalse(credit_calls)
        self.assertEqual(reads, 0)
        payload = json.dumps(credit_events, ensure_ascii=False)
        self.assertIn("нельзя начислить", payload)
        self.assertNotIn("100 долларов", payload)
        self.assertFalse(any(event.get("buttons") for event in credit_events))

    async def test_foreign_and_unknown_conversation_share_the_same_404(self):
        if not self._v2_ready():
            self.skipTest("CHAT_DIALOG_V2 route is not wired on this branch")
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        import httpx

        from agent import main
        from agent.db import Database

        origin = {"Origin": "http://localhost:3000"}
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "owners.db")
            try:
                app = main.create_app(stand=self.FakeStand(), db=database, cookie_secure=False)
                with patch.object(main, "_production_dialog_ports") as ports:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://localhost", headers=origin,
                    ) as client:
                        for username in ("9000000001", "9000000002"):
                            login = await client.post("/api/session/login", json={"username": username, "password": "test"})
                            self.assertEqual(login.status_code, 200)
                            if username == "9000000001":
                                created = await client.post("/api/conversations", json={})
                                conversation_id = created.json()["id"]
                        responses = [
                            await client.post("/api/chat", json={"message": "Проверь баланс", "conversation_id": id_})
                            for id_ in (conversation_id, "missing-conversation")
                        ]
                    self.assertEqual([response.status_code for response in responses], [404, 404])
                    self.assertEqual(responses[0].json(), responses[1].json())
                    ports.assert_not_called()
            finally:
                database.close()
