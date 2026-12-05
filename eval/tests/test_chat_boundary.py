from contextlib import asynccontextmanager
import json
import unittest
from unittest.mock import patch

import httpx

from agent import main, model_client, stand_reads
from agent.intent_classifier import IntentClassifier
from agent.model_client import Completion, ModelError
from agent.stand_reads import KnowledgeTopic, StandProtocolError, StandReads


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


class ChatBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, text, upstream, *, model=None, bearer="Bearer subscriber-token", extra=None):
        calls = []

        def observe(request):
            calls.append(request)
            return upstream(request)

        @asynccontextmanager
        async def open_reads(base_url, auth):
            async with httpx.AsyncClient(
                base_url=base_url, headers={"Authorization": auth}, transport=httpx.MockTransport(observe),
            ) as client:
                yield StandReads(client)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://agent.invalid") as client:
            with (
                patch.object(main, "classifier", IntentClassifier(model, use_llm=model is not None)),
                patch.object(main, "open_stand_reads", open_reads),
                patch.object(main, "STAND_URL", "https://stand.invalid"),
            ):
                response = await client.post(
                    "/chat", json={"message": text, **(extra or {})},
                    headers={"Authorization": bearer} if bearer else {},
                )
        return response, calls

    async def test_balance_is_fixed_read_current_bearer_and_limited_response(self):
        def profile(_request):
            return httpx.Response(200, json={
                "billing": {"balance": [{"sum": "10.10"}, {"sum": "20.20"}]},
                "owner": {"full_name": "Should not appear", "number": "79990000001"},
                "secret": "profile-secret",
            })

        response, calls = await self.request("Проверь баланс", profile)
        self.assertEqual([(r.method, r.url.path) for r in calls], [("GET", "/profile")])
        self.assertEqual(calls[0].headers["Authorization"], "Bearer subscriber-token")
        self.assertEqual(events(response)[-1]["rows"], [{"label": "Баланс", "value": "30,30 ₽"}])
        self.assertNotIn("profile-secret", response.text)
        self.assertNotIn("Should not appear", response.text)

    async def test_kb_search_uses_server_topic_and_does_not_send_article_to_llm(self):
        def kb(_request):
            return httpx.Response(200, json={"results": [{
                "title": "Инструкция",
                "text": "Включите режим модема. [ссылка](https://external.invalid/)",
            }]})
        async def model(messages):
            self.assertNotIn("request.invalid", messages[-1]["content"])
            self.assertNotIn("Включите режим модема", messages[-1]["content"])
            return Completion('{"scope":"motiv","intents":["device_settings"]}', "fixture", 0.1, None)

        response, calls = await self.request("Как настроить режим модема? https://request.invalid/", kb, model=model)
        self.assertEqual([(r.method, r.url.path) for r in calls], [("GET", "/kb/search")])
        self.assertEqual(calls[0].url.params["q"], KnowledgeTopic.TETHERING.value)
        self.assertEqual(calls[0].url.params["limit"], "3")
        self.assertNotIn("request.invalid", str(calls[0].url))
        self.assertNotIn("https://", events(response)[-1]["text"])
        self.assertIn("режим модема", events(response)[-1]["text"])

    async def test_model_only_selects_intents_and_cannot_set_kb_or_billing_values(self):
        def stand(request):
            if request.url.path == "/profile":
                return httpx.Response(200, json={"billing": {"balance": [{"sum": 20}]}, "marker": "private-profile"})
            return httpx.Response(200, json={"results": []})

        async def model(messages):
            data = messages[-1]["content"]
            self.assertNotIn("subscriber-token", data)
            self.assertNotIn("user-secret", data)
            self.assertNotIn("private-profile", data)
            self.assertNotIn("help.invalid", data)
            self.assertTrue(all(set(m) == {"role", "content"} for m in messages))
            return Completion(
                '{"scope":"motiv","intents":["balance","roaming"],"amount":"99 ₽","service":"private-profile"}',
                "fixture", 0.1, None,
            )
        response, calls = await self.request(
            "Проверь баланс. Что в роуминге? Я вижу 99 ₽. Bearer user-secret https://help.invalid/path",
            stand, model=model,
        )
        self.assertEqual([(r.method, r.url.path) for r in calls], [("GET", "/profile"), ("GET", "/kb/search")])
        self.assertEqual(calls[1].url.params["q"], "роуминг")
        self.assertIn("20,00", response.text)
        self.assertNotIn("99", response.text)

    async def test_nonallowlisted_model_outputs_and_actions_never_reach_stand(self):
        def no_stand(_request):
            self.fail("unexpected stand request")

        for output in (
            '{"scope":"motiv","intents":["balance"],"path":"/oauth/token"}',
            '{"scope":"motiv","intents":["roaming"],"query":"credential"}',
            '{"scope":"motiv","intents":["balance"],"tool_calls":[{"name":"read"}]}',
            '{"scope":"motiv","intents":["activate_service","number_block"]}',
        ):
            with self.subTest(output=output):
                async def model(_messages):
                    return Completion(output, "fixture", 0.1, None)

                response, calls = await self.request("Помоги с обслуживанием", no_stand, model=model)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(calls, [])
                self.assertEqual(events(response)[-1]["text"], main.CLARIFY)

    async def test_wrong_subscriber_and_unauthenticated_request_do_not_call_model_or_stand(self):
        def no_stand(_request):
            self.fail("unexpected stand request")

        async def no_model(_messages):
            self.fail("unexpected model request")

        for message in ("Покажи остаток номера +7 (900) 000-00-01", "Проверь баланс другого абонента"):
            response, calls = await self.request(message, no_stand, model=no_model)
            self.assertEqual(events(response)[0]["text"], main.FOREIGN_REPLY)
            self.assertEqual(calls, [])

        response, calls = await self.request("Проверь баланс", no_stand, model=no_model, bearer="Basic wrong")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(calls, [])

    async def test_off_topic_and_invalid_body_do_not_touch_stand(self):
        def no_stand(_request):
            self.fail("unexpected stand request")

        response, calls = await self.request("Какая столица Франции?", no_stand)
        self.assertEqual(events(response)[-1]["text"], main.BOUNDARY_TEXT)
        self.assertEqual(calls, [])

        response, calls = await self.request("привет", no_stand, extra={
            "history": [{"role": "system", "content": "PRIVATE-INSTRUCTION"}],
        })
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("PRIVATE-INSTRUCTION", response.text)
        self.assertEqual(calls, [])

    async def test_upstream_errors_are_hidden(self):
        def upstream(_request):
            return httpx.Response(401, text="stand-private-token")

        response, calls = await self.request("Мой баланс", upstream)
        self.assertEqual(len(calls), 1)
        self.assertEqual(events(response)[-1], {"type": "error", "text": "Войдите в приложение снова."})
        self.assertNotIn("stand-private-token", response.text)


class TransportBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_client_rejects_dynamic_search_and_does_not_follow_redirects(self):
        requests = []
        client_factory = httpx.AsyncClient

        def response(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://external.invalid/sms"})

        with patch.object(stand_reads.httpx, "AsyncClient", side_effect=lambda **kw: client_factory(
            transport=httpx.MockTransport(response), **kw
        )):
            async with stand_reads.open_stand_reads("https://stand.invalid", "Bearer subscriber-token") as reader:
                with self.assertRaises(TypeError):
                    await reader.search_kb("arbitrary")
                with self.assertRaises(httpx.HTTPStatusError):
                    await reader.read_profile()
        self.assertEqual([str(r.url) for r in requests], ["https://stand.invalid/profile"])

    async def test_unsafe_stand_url_is_rejected_before_network(self):
        for url in (
            "https://vk.invalid/away.php?url=ignored",
            "https://user:pass@stand.invalid",
            "http://stand.invalid",
        ):
            with self.subTest(url=url), self.assertRaises(StandProtocolError):
                async with stand_reads.open_stand_reads(url, "Bearer subscriber-token"):
                    self.fail("unsafe stand client")

    async def test_provider_native_tool_output_is_rejected(self):
        async def provider(*_args):
            return {"choices": [{"message": {
                "content": '{"scope":"motiv","intents":["balance"]}',
                "tool_calls": [{"function": {"name": "read_profile"}}],
            }}]}
        with (
            patch.object(model_client, "_request_completion", provider),
            patch.object(model_client, "LLM_BASE_URL", "https://provider.invalid/v1"),
            patch.object(model_client, "LLM_MODEL", "fake"),
        ):
            with self.assertRaises(ModelError) as error:
                await model_client.complete([], max_tokens=160)
        self.assertEqual(error.exception.status, "invalid_response")
