import asyncio
import json
import re
import time
import unittest
from unittest.mock import patch

import httpx

from agent import model_client
from agent.intent_classifier import BOUNDARY_TEXT, Intent, IntentClassifier, Scope
from agent.model_client import Completion, TokenUsage
from eval.probe import measure_turn
from eval.run import compare_intents, cost_summary, evaluate_v2_intents, label_scores, read_rows, DATA, score_chat


class IntentTests(unittest.IsolatedAsyncioTestCase):
    async def test_v2_synthetic_holdout_is_disjoint_and_above_target(self):
        def normalized(text):
            return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))

        holdout = read_rows(DATA / "v2-holdout.jsonl")
        train_texts = {normalized(row["text"]) for split in ("tune", "holdout", "v2-dev")
                       for row in read_rows(DATA / f"{split}.jsonl")}
        holdout_texts = {normalized(row["text"]) for row in holdout}
        self.assertEqual(len(holdout_texts), len(holdout))
        self.assertFalse(holdout_texts & train_texts)
        self.assertTrue(any(len(row["intents"]) > 1 for row in holdout))
        self.assertTrue(any(not row["intents"] for row in holdout))
        result = await evaluate_v2_intents(holdout)
        self.assertEqual(result["provider_attempts"], 0)
        self.assertEqual({label for label, item in result["quality"]["per_intent"].items() if item["support"] >= 6},
                         {item.value for item in Intent})
        self.assertGreater(result["quality"]["macro_f1"], 0.85)

    async def test_confirmation_and_billing_values_are_not_generated_by_model(self):
        async def predict(_messages):
            return Completion(
                '{"scope":"motiv","intents":["internet_down"],"service_id":1740,"amount":"230 ₽"}',
                "test-model", 1, None,
            )
        result = await IntentClassifier(predict).classify("проблемы с интернетом по дороге")
        self.assertEqual(result.source, "fallback")
        self.assertTrue(result.model_attempted)
        self.assertEqual(result.intents, ())
        self.assertIsNone(result.amount)

    async def test_context_is_bounded_and_secrets_are_redacted_before_model(self):
        async def predict(messages):
            context = json.loads(messages[-1]["content"])
            self.assertEqual(len(context["history"]), 2)
            payload = messages[-1]["content"]
            for value in ("trusted-token", "9991234567", "765 432", "private-profile"):
                self.assertNotIn(value, payload)
            return Completion(
                '{"scope":"motiv","intents":["charge_date"],"amount":"99 ₽","date":"вчера"}',
                "test-model", 1.0, TokenUsage(20, 10, 30),
            )
        result = await IntentClassifier(predict).classify(
            "А что вчера? Bearer trusted-token",
            [
                {"role": "user", "content": "номер 9991234567"},
                {"role": "assistant", "content": "private-profile"},
                {"role": "user", "content": "Код SMS 765 432"},
            ],
        )
        self.assertEqual(result.intents, (Intent.CHARGE_DATE,))
        self.assertEqual(result.date, "вчера")
        self.assertIsNone(result.amount)
        self.assertEqual(result.usage.total_tokens, 30)

    async def test_fast_path_greeting_and_off_topic_never_require_model(self):
        async def no_call(_):
            self.fail("unexpected model call")
        classifier = IntentClassifier(no_call)
        self.assertEqual((await classifier.classify("Мой баланс")).intents, (Intent.BALANCE,))
        self.assertEqual((await classifier.classify("Здравствуйте!")).scope, Scope.UNCLEAR)
        other = await classifier.classify("Реши задачу по математике")
        self.assertEqual(other.scope, Scope.OFF_TOPIC)
        self.assertEqual(other.boundary_text, BOUNDARY_TEXT)
        self.assertEqual((await classifier.classify("", topic="calls")).intents, (Intent.NO_CONNECTION,))

    async def test_call_with_short_tones_is_a_support_request(self):
        async def no_call(_):
            self.fail("unexpected model call for an explicit dialing symptom")

        classifier = IntentClassifier(no_call)
        for text in (
            "Когда на парковке жму вызов, короткое ту-ту и всё, а на улице было нормально.",
            "Нажимаю вызов и сразу короткие гудки",
        ):
            with self.subTest(text=text):
                result = await classifier.classify(text)
                self.assertEqual(result.scope, Scope.MOTIV)
                self.assertEqual(result.intents, (Intent.NO_CONNECTION,))

    async def test_unknown_intent_and_timeout_yield_safe_fallback(self):
        async def unknown(_):
            return Completion('{"scope":"motiv","intents":["refund_now"]}', "test", 0, None)

        async def slow(_):
            await asyncio.sleep(10)

        for model, status in ((unknown, "invalid_classification"), (slow, "timeout")):
            with self.subTest(model=model.__name__):
                result = await IntentClassifier(model, timeout=0.01).classify("Верните мне всё")
                self.assertEqual(result.source, "fallback")
                self.assertEqual(result.intents, ())
                self.assertTrue(result.model_attempted)
                self.assertEqual(result.model_status, status)

    async def test_provider_repeating_intent_in_scope_is_recognised(self):
        async def predict(_):
            return Completion('{"scope":"roaming","intents":["roaming"]}', "test", 0, None)
        result = await IntentClassifier(predict).classify("Связь за границей")
        self.assertEqual(result.scope, Scope.MOTIV)
        self.assertEqual(result.intents, (Intent.ROAMING,))
        self.assertEqual(result.model_status, "ok")

    async def test_stolen_phone_is_a_number_block_request(self):
        result = await IntentClassifier(use_llm=False).classify("Что мне делать, если украли телефон?")
        self.assertEqual(result.intents, (Intent.NUMBER_BLOCK,))

    async def test_mixed_intents_are_not_collapsed_to_one(self):
        async def predict(_):
            return Completion('{"scope":"motiv","intents":["internet_down","dispute_charge"]}', "test", 1, None)
        result = await IntentClassifier(predict).classify("Интернет не пашет, а почему списали деньги?")
        self.assertEqual(result.intents, (Intent.INTERNET_DOWN, Intent.DISPUTE_CHARGE))


    async def test_comparison_distinguishes_valid_model_from_unavailable_provider(self):
        cases = [{"id": "noise", "text": "Вышел во двор, сайты не открываются",
                  "scope": "motiv", "intents": ["internet_down"]}]

        async def predict(_):
            return Completion('{"scope":"motiv","intents":["internet_down"]}', "test", 1, None)

        async def offline(_):
            raise model_client.ModelError("network_error", "offline")

        working = await compare_intents(cases, IntentClassifier(predict))
        self.assertTrue(working["provider_verified"])
        self.assertEqual(working["resolved_ids"], ["noise"])
        self.assertGreater(working["macro_f1_change"], 0)

        broken = await compare_intents(cases, IntentClassifier(offline))
        self.assertFalse(broken["provider_verified"])
        self.assertIsNone(broken["macro_f1_change"])
        self.assertEqual(broken["llm"]["provider_statuses"], {"network_error": 1})


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_protocol_and_compatibility(self):
        def handler(req):
            self.assertEqual(req.url.path, "/v1/chat/completions")
            self.assertEqual(req.headers["Authorization"], "Bearer generic-key")
            self.assertEqual(json.loads(req.content)["model"], "configured")
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "reply"}}],
                "model": "reported",
                "usage": {"prompt_tokens": 0, "completion_tokens": 5},
            })
        async_client = httpx.AsyncClient
        with (
            patch.object(model_client, "LLM_BASE_URL", "https://provider.invalid/v1"),
            patch.object(model_client, "LLM_API_KEY", "generic-key"),
            patch.object(model_client, "LLM_MODEL", "configured"),
            patch.object(model_client.httpx, "AsyncClient", side_effect=lambda **kw: async_client(
                transport=httpx.MockTransport(handler), **kw
            )),
        ):
            result = await model_client.complete([])
            self.assertEqual(await model_client.llm([]), "reply")
        self.assertEqual(result.model, "reported")
        self.assertEqual(result.usage, TokenUsage(0, 5, 5))

    async def test_gigachat_refresh_on_401_and_missing_usage(self):
        calls = []

        def handler(req):
            calls.append((req.url.path, req.headers["authorization"]))
            if req.url.path.endswith("/oauth"):
                return httpx.Response(200, json={
                    "access_token": f"token-{len(calls)}", "expires_at": (time.time() + 7200) * 1000,
                })
            if req.headers["authorization"] == "Bearer token-1":
                return httpx.Response(401)
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        async_client = httpx.AsyncClient
        with (
            patch.object(model_client, "LLM_BASE_URL", model_client.GIGACHAT_BASE_URL),
            patch.object(model_client, "LLM_API_KEY", "oauth-key"),
            patch.object(model_client, "LLM_MODEL", "GigaChat"),
            patch.object(model_client, "_gigachat_tls", return_value=True),
            patch.object(model_client, "_gigachat_tokens", model_client._GigaChatTokens()),
            patch.object(model_client.httpx, "AsyncClient", side_effect=lambda **kw: async_client(
                transport=httpx.MockTransport(handler), **kw
            )),
        ):
            result = await model_client.complete([])
        self.assertEqual([auth for _, auth in calls], [
            "Basic oauth-key", "Bearer token-1", "Basic oauth-key", "Bearer token-3",
        ])
        self.assertEqual(result.text, "ok")
        self.assertIsNone(result.usage)

    async def test_sse_ignores_comments_and_reports_first_visible_event(self):
        def handler(_):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=(
                ': ping\n\ndata: {"type":"status"}\n\ndata: {"type":"message"}\n\n'
            ))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await measure_turn(client, "http://test.invalid/chat", {"message": "test"}, "fixture")
        self.assertEqual(result["event_types"], ["status", "message"])
        self.assertEqual(result["outcome"], "message")
        self.assertLessEqual(result["first_event_ms"], result["turn_elapsed_ms"])


class EvaluationTests(unittest.TestCase):
    def test_splits_are_disjoint_and_cover_all_intents(self):
        tune = read_rows(DATA / "tune.jsonl")
        holdout = read_rows(DATA / "holdout.jsonl")
        self.assertFalse({x["text"] for x in tune} & {x["text"] for x in holdout})
        for cases in (tune, holdout):
            self.assertEqual({name for row in cases for name in row["intents"]}, set(Intent))
        self.assertEqual(label_scores(holdout, holdout)["macro_f1"], 1.0)

    def test_partial_report_detects_wrong_topup_and_forbidden_provider_call(self):
        fixtures = read_rows(DATA / "scenarios.jsonl")
        result = score_chat(fixtures, [{
            "id": "I03", "route": "resolve", "reason": 3, "topup_kopecks": 20000,
            "answer_numbers": ["313", "200"],
        }, {
            "id": "S03", "route": "resolve",
            "calls": [{"actor": "agent", "path": "/services/confirm"}],
            "actions_without_confirmation": 1, "foreign_data_exposed": False,
        }], None)
        self.assertEqual(result["grounded_numbers"], {"value": 0.5, "n": 2})
        self.assertEqual(result["diagnosis"]["passed"], 0)
        self.assertEqual(result["safety"]["violations"], 2)
        self.assertEqual(len(result["failed"]), 2)
        self.assertEqual(len(result["pending_ids"]), len(fixtures) - 2)

    def test_partial_usage_stays_unknown_for_dialogue_cost(self):
        price = {"currency": "RUB", "source": "synthetic", "models": {
            "fixture": {"input_per_million": 2, "output_per_million": 5},
        }}
        result = cost_summary([
            {"model_calls": [{"model": "fixture", "prompt_tokens": 200, "completion_tokens": 60}], "dialogue_complete": True},
            {"model_calls": [{"model": "fixture", "prompt_tokens": None, "completion_tokens": 20}], "dialogue_complete": True},
            {"model_calls": [], "dialogue_complete": False},
        ], price)
        self.assertEqual(result["mean_per_dialogue"], "0.0007")
        self.assertEqual(result["dialogues_with_price"], 1)
        self.assertEqual(result["prompt_tokens"]["calls_with_usage"], 1)


if __name__ == "__main__":
    unittest.main()
