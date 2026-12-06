import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx

from agent import main
from agent.db import Database
from agent.intent_classifier import IntentClassifier
from test_billing_domain import profile, offer


class ChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_signal_checks_profile_directly_and_allows_switching_to_internet(self):
        data = profile()
        data["regional_restriction"] = True
        _, events, calls = await self.request({"message": "Нет сети"}, data)
        answer = next(event for event in events if event["type"] == "message")
        self.assertIn("баланс 120,00 ₽", answer["text"])
        self.assertIn("авиарежим", answer["text"])
        self.assertNotIn(main.CONNECTION_QUESTION, answer["text"])
        self.assertEqual(calls, ["GET /profile"])

        _, events, calls = await self.request({
            "message": "Не работает интернет",
            "history": [{"role": "assistant", "content": main.CONNECTION_QUESTION}],
        }, data)
        answer = next(event for event in events if event["type"] == "message")
        self.assertIn("белого списка", answer["text"])
        self.assertEqual(calls, ["GET /profile"])

    async def test_stolen_phone_gets_relevant_operator_offer(self):
        _, events, calls = await self.request({"message": "Что мне делать, если украли телефон?"}, profile())
        answer = next(event for event in events if event["type"] == "message")
        self.assertIn("заблокировать", answer["text"])
        self.assertEqual(answer["buttons"][0]["text"], "Соедините с оператором")
        self.assertEqual(calls, [])

    async def test_regional_restriction_explains_whitelist_and_links_to_official_page(self):
        data = profile()
        data["regional_restriction"] = True
        _, events, calls = await self.request({"message": "Не работает интернет"}, data)
        self.assertEqual(calls, ["GET /profile"])
        answer = next(event for event in events if event["type"] == "message")
        self.assertIn("белого списка", answer["text"])
        self.assertIn("Срок снятия ограничения неизвестен", answer["text"])
        self.assertEqual(answer["buttons"], [{"kind": "link", "label": "Список доступных ресурсов",
                                               "url": "https://whitelist.motivtelecom.ru/"}])

    def test_apn_answer_uses_verified_access_point_from_kb(self):
        articles = [{"text": "Для доступа в Интернет используются точки доступа (APN): "
                             "inet.ycc.ru, sip.ycc.ru (при заказанной услуге Публичный статический IP-адрес)"}]
        self.assertEqual(main._kb_answer(articles, main.KnowledgeTopic.APN),
                         "Для мобильного интернета укажите точку доступа APN: inet.ycc.ru.")
        self.assertNotIn("inet.ycc.ru", main._kb_answer([{"text": "Настройки точки доступа отсутствуют."}],
                                                       main.KnowledgeTopic.APN))

    async def test_apn_failure_continuation_requests_handoff(self):
        body = {"message": "Не помогло", "history": [
            {"role": "user", "content": "Не работает интернет"},
            {"role": "assistant", "content": "Проверьте настройки APN.\n\nПроверить результат настройки:"},
        ]}
        _, events, calls = await self.request(body, profile())
        self.assertEqual(calls, ["GET /profile"])
        self.assertFalse(any(event["type"] in {"handoff", "handoff_offer"} for event in events))
        self.assertIn("с сохранением истории", events[-1]["text"])

    async def test_empty_pack_only_offers_available_service(self):
        data = profile()
        data["billing"]["resourcePack"][0]["volume"] = 0
        data["available_services"] = []
        _, events, _ = await self.request({"message": "Не работает интернет"}, data)
        messages = " ".join(event.get("text", "") for event in events)
        self.assertIn("Пакет интернета исчерпан", messages)
        self.assertNotIn("выберите доступную услугу", messages)
        self.assertFalse(any(button.get("kind") == "service" for event in events for button in event.get("buttons", [])))
        data["billing"]["balance"][0]["sum"] = 500
        data["available_services"] = [offer(1740, 230)]
        _, events, _ = await self.request({"message": "Не работает интернет"}, data)
        self.assertTrue(any(button.get("service_id") == 1740 for event in events for button in event.get("buttons", [])))
        self.assertIn("выберите доступную услугу", " ".join(event.get("text", "") for event in events))

    async def test_greeting_offers_help_without_hiding_explicit_request(self):
        for greeting in ("Здравствуйте", "Привет!", "Доброе утро"):
            _, events, calls = await self.request({"message": greeting}, profile())
            self.assertEqual(calls, [])
            self.assertIn("Здравствуйте!", events[-1]["text"])
            self.assertIn("Чем могу помочь?", events[-1]["text"])
            self.assertEqual([b["label"] for b in events[-1]["buttons"]],
                             ["Проверить интернет", "Проблема со связью", "Разобрать списание"])
        _, events, calls = await self.request({"message": "Здравствуйте, проверь баланс"}, profile())
        self.assertEqual(calls, ["GET /profile"])
        self.assertTrue(any(e.get("type") == "card" for e in events))

    async def test_yesterday_uses_local_midnight_and_never_falls_back_to_recent_charges(self):
        # 00:05 on December 5 locally, still December 4 in UTC.
        now = datetime(2026, 12, 4, 19, 5, tzinfo=timezone.utc)
        p = profile()
        p['detalization'] = {'operations': [
            {'type': 'call', 'price': 13, 'date': stamp}
            for stamp in ('2026-12-03T23:59:59', '2026-12-04T00:00:00',
                          '2026-12-04T23:59:59', '2026-12-05T00:00:00')
        ]}
        with patch('agent.chat_scenarios.datetime', wraps=datetime) as clock:
            clock.now.side_effect = lambda tz: now.astimezone(tz)
            body = {'message': 'За что списали вчера?'}
            _, events, calls = await self.request(body, p)
            self.assertEqual(calls, ['GET /profile'])
            answers = [e['text'] for e in events if e['type'] == 'message']
            self.assertEqual(answers, ['04.12.2026 23:59 · Звонок · 13,00 ₽.',
                                       '04.12.2026 00:00 · Звонок · 13,00 ₽.'])
            p['detalization']['operations'] = p['detalization']['operations'][::3]
            _, events, _ = await self.request(body, p)
            self.assertEqual(events[-1]['text'], 'В доступной детализации нет списаний за 04.12.2026.')
            del p['detalization']
            _, events, _ = await self.request(body, p)
            self.assertIn('Проверить списания за 04.12.2026 не удалось', events[-1]['text'])

    async def test_tariff_question_includes_actual_fee(self):
        data = json.loads((Path(__file__).parents[1] / 'agent/tests/fixtures/profile_restriction.json').read_text('utf8'))
        for fee, expected in [('313', '313,00 ₽'), ('0', '0,00 ₽'), (None, 'Нет данных')]:
            data['roaming']['tariff']['constructor']['abon'] = fee
            _, events, calls = await self.request({'message': 'Сколько стоит мой тариф?'}, data)
            self.assertEqual(calls, ['GET /profile'])
            rows = {r['label']: r['value'] for r in events[-1]['rows']}
            self.assertEqual(rows, {'Тариф': 'Свой тариф Свердловская', 'Абонплата': expected})

    async def test_distinct_answers_on_same_restricted_profile(self):
        data = json.loads((Path(__file__).parents[1] / 'agent/tests/fixtures/profile_restriction.json').read_text('utf8'))
        for query, answer, expected_calls in [
            ('Не работает интернет', 'белого списка', ['GET /profile']),
            ('Медленно работает интернет', 'Измерить скорость соединения не удалось', ['GET /profile']),
            ('Сколько осталось интернета?', 'Остаток', ['GET /profile']),
            ('Как раздать интернет?', 'инструкции', ['GET /kb/search']),
            ('Интернет', 'хотите узнать', []),
            ('За что оплатили?', 'Свой тариф Свердловская', ['GET /profile']),
            ('Последнее пополнение', 'пополнение в истории', ['GET /profile']),
        ]:
            with self.subTest(query=query):
                _, events, calls = await self.request({'message': query}, data)
                self.assertEqual(calls, expected_calls)
                output = json.dumps(events, ensure_ascii=False)
                self.assertIn(answer, output)
                self.assertNotIn('…', output)
                self.assertNotIn('...', output)

    async def request(self, body, data):
        calls = []

        class Reader:
            async def read_profile(self):
                calls.append('GET /profile')
                return data

            async def search_kb(self, topic):
                calls.append('GET /kb/search')
                return []

        @asynccontextmanager
        async def open_reads(*args):
            yield Reader()

        with patch.object(main, 'open_stand_reads', open_reads), patch.object(main, 'classifier', IntentClassifier(use_llm=False)):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://local') as client:
                r = await client.post('/chat', json=body, headers={'Authorization': 'Bearer test-token'})
        events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith('data: ')]
        return r, events, calls

    async def test_topic_connects_domain_to_sse(self):
        p = profile()
        p['billing']['resourcePack'][0]['volume'] = 0
        p['roaming']['status_id'] = 3
        r, events, calls = await self.request({'topic': 'internet'}, p)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(events[0]['type'], 'status')
        result = next(e for e in events if e['type'] == 'card')
        self.assertEqual(result['buttons'][0]['amount'], 193.01)
        self.assertEqual(calls, ['GET /profile'])

    async def test_missing_subscription_never_builds_payment(self):
        p = profile()
        p['billing']['resourcePack'][0]['volume'] = 0
        p['roaming'] = {'status_id': 3}
        _, events, _ = await self.request({'message': 'Не работает интернет'}, p)
        self.assertFalse(any(b['kind'] == 'topup' for e in events for b in e.get('buttons', [])))

    async def test_service_is_only_a_proposal(self):
        p = profile()
        p['available_services'] = [offer(1740, 230)]
        _, events, calls = await self.request({'message': 'Подключить пакет интернета'}, p)
        button = next(e for e in events if e['type'] == 'card')['buttons'][0]
        self.assertEqual(button['service_id'], 1740)
        self.assertEqual(calls, ['GET /profile'])

    async def test_operator_is_only_an_event_for_frontend(self):
        for text in ('Соедините с оператором', 'Оператор', 'Специалист'):
            with self.subTest(text=text):
                _, events, calls = await self.request({'message': text}, profile())
                self.assertEqual(events[-1]['type'], 'message')
                self.assertIn('с сохранением истории', events[-1]['text'])
                self.assertEqual(calls, ['GET /profile'])

    async def test_message_and_topic_are_mutually_exclusive(self):
        r, _, calls = await self.request({'message': 'Баланс', 'topic': 'internet'}, profile())
        self.assertEqual(r.status_code, 422)
        self.assertEqual(calls, [])


class PersistedChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_tariff_price_followup_and_topic_change(self):
        class Stand:
            async def token_password(self, username, password):
                return SimpleNamespace(access_token="account-token", refresh_token=None, expires_in=600)
            async def get_profile(self, token):
                return SimpleNamespace(owner_id="account")

        data = profile()
        data["billing"]["tariff"] = {"tariffPlan": {"name": "Тестовый"}}
        class Reader:
            async def read_profile(self):
                return data

        @asynccontextmanager
        async def open_reads(*_args):
            yield Reader()

        origin = {"Origin": "http://localhost:3000"}
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "chat.db")
            app = main.create_app(stand=Stand(), db=database, cookie_secure=False)
            try:
                with patch.object(main, "open_stand_reads", open_reads), patch.object(
                    main, "classifier", IntentClassifier(use_llm=False)
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                        await client.post("/api/session/login", json={"username": "03", "password": "test"}, headers=origin)
                        created = await client.post("/api/conversations", json={}, headers=origin)
                        conversation_id = created.json()["id"]
                        async def send(text):
                            response = await client.post("/api/chat", json={"message": text, "conversation_id": conversation_id}, headers=origin)
                            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                        await send("Какой у меня тариф?")
                        await client.get(f"/api/conversations/{conversation_id}")
                        events = await send("а сколько он стоит")
                        card = next(event for event in events if event["type"] == "card")
                        self.assertEqual(card["title"], "Стоимость тарифа")
                        self.assertIn({"label": "Абонплата", "value": "313,00 ₽"}, card["rows"])
                        events = await send("Проверь баланс")
                        self.assertIn("Баланс", json.dumps(events, ensure_ascii=False))
                        events = await send("а сколько он стоит?")
                        answers = [event for event in events if event["type"] == "message"]
                        self.assertIn("Уточните, стоимость чего", answers[-1]["text"])
            finally:
                database.close()

    async def test_connection_clarification_does_not_repeat_after_reopening(self):
        reads = []
        class Stand:
            async def token_password(self, username, password):
                return SimpleNamespace(access_token="account-token", refresh_token=None, expires_in=600)

            async def get_profile(self, token):
                return SimpleNamespace(owner_id="account")

        class Reader:
            async def read_profile(self):
                reads.append(True)
                return profile()

        @asynccontextmanager
        async def open_reads(*_args):
            yield Reader()

        origin = {"Origin": "http://localhost:3000"}
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "chat.db")
            app = main.create_app(stand=Stand(), db=database, cookie_secure=False)
            try:
                with patch.object(main, "open_stand_reads", open_reads), patch.object(
                    main, "classifier", IntentClassifier(use_llm=False)
                ):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
                    ) as client:
                        await client.post("/api/session/login", json={"username": "03", "password": "test"}, headers=origin)
                        created = await client.post("/api/conversations", json={}, headers=origin)
                        conversation_id = created.json()["id"]
                        async def send(text):
                            response = await client.post(
                                "/api/chat", json={"message": text, "conversation_id": conversation_id}, headers=origin,
                            )
                            response.raise_for_status()
                            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

                        first = await client.post(
                            "/api/chat",
                            json={"message": "Я перезагрузила телефон, но сеть всё равно не работает",
                                  "conversation_id": conversation_id},
                            headers=origin,
                        )
                        self.assertIn(main.CONNECTION_QUESTION, first.text)
                        await client.get(f"/api/conversations/{conversation_id}")
                        events = await send("нет сети, со вчера")
                        answer = next(event for event in events if event["type"] == "message")
                        self.assertNotIn(main.CONNECTION_QUESTION, answer["text"])
                        self.assertIn("баланс 120,00 ₽", answer["text"])
                        self.assertIn("авиарежим", answer["text"])
                        self.assertIn(main.CONNECTION_SIGNAL_NOTE, answer["text"])
                        self.assertEqual(len(reads), 2)
                        self.assertFalse(any(event["type"] == "handoff" for event in events))

                        events = await send("Не помогло")
                        answer = next(event for event in events if event["type"] == "message")
                        self.assertIn(main.CONNECTION_OPERATOR_OFFER, answer["text"])
                        self.assertEqual(answer["buttons"][0]["text"], "Соедините с оператором")
                        self.assertEqual(len(reads), 3)
                        self.assertFalse(any(event["type"] == "handoff" for event in events))

                        events = await send(answer["buttons"][0]["text"])
                        handoff = next(event for event in events if event["type"] == "handoff_offer")
                        self.assertIn("нет сети, со вчера", handoff["question"])
                        self.assertEqual(len(reads), 4)
            finally:
                database.close()

    def test_connection_facts_only_include_confirmed_data(self):
        data = profile()
        data["billing"]["services"]["service"].extend([
            {"id": 1, "is_blocked": False}, {"id": 1256, "is_blocked": True},
        ])
        text = main._connection_facts(data)
        self.assertIn("исходящие звонки подключены", text)
        self.assertIn("входящие звонки ограничены", text)
        self.assertIn("баланс 120,00 ₽", text)
        self.assertIn("Не удалось получить данные", main._connection_facts({}))

    async def test_store_session_bound_turn_with_live_profile_shape(self):
        class Stand:
            async def token_password(self, username, password):
                return SimpleNamespace(
                    access_token=f"account-{username}", refresh_token=None, expires_in=600,
                )

            async def get_profile(self, token):
                return SimpleNamespace(owner_id=token.removeprefix("account-"))

        fixture = Path(__file__).resolve().parents[1] / "agent/tests/fixtures/profile_status3.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        bearers = []

        class Reader:
            async def read_profile(self):
                return data

        @asynccontextmanager
        async def open_reads(_base_url, bearer):
            bearers.append(bearer)
            yield Reader()

        origin = {"Origin": "http://localhost:3000"}
        credentials = {"username": "9000000003", "password": "test-password"}
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "chat.db")
            app = main.create_app(stand=Stand(), db=database, cookie_secure=False)
            try:
                with patch.object(main, "open_stand_reads", open_reads), patch.object(
                    main, "classifier", IntentClassifier(use_llm=False),
                ):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                    ) as owner, httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                    ) as other:
                        login = await owner.post("/api/session/login", json=credentials, headers=origin)
                        self.assertEqual(login.status_code, 200)
                        self.assertNotIn("refresh_token", login.json())
                        created = await owner.post("/api/conversations", json={}, headers=origin)
                        self.assertEqual(created.status_code, 200)
                        conversation_id = created.json()["id"]
                        other_login = await other.post(
                            "/api/session/login", json={**credentials, "username": "9000000008"}, headers=origin,
                        )
                        self.assertEqual(other_login.status_code, 200)
                        payload = {"topic": "internet", "conversation_id": conversation_id}
                        foreign = await other.post("/api/chat", json=payload, headers=origin)
                        self.assertEqual(foreign.status_code, 404)
                        denied = await owner.post(
                            "/api/chat", json=payload, headers={"Origin": "https://untrusted.invalid"},
                        )
                        self.assertEqual(denied.status_code, 403)
                        self.assertEqual(bearers, [])
                        stream = await owner.post(
                            "/api/chat", json=payload, headers={**origin, "Authorization": "Bearer account-9000000008"},
                        )
                        self.assertEqual(stream.status_code, 200)
                        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
                        self.assertEqual(events[0]["type"], "status")
                        card = next(event for event in events if event["type"] == "card")
                        self.assertEqual(card["buttons"][0]["amount"], 193.01)
                        self.assertEqual(bearers, ["Bearer account-9000000003"])
                        reopened = await owner.get(f"/api/conversations/{conversation_id}")
                        self.assertEqual(reopened.status_code, 200)
                        history = reopened.json()["messages"]
                        self.assertEqual([item["role"] for item in history], ["assistant", "user", "assistant"])
                        self.assertEqual(history[1]["content"], "Не работает интернет")
                        self.assertIn("193,01", history[2]["content"])
                        self.assertNotIn("buttons", history[2])
            finally:
                database.close()
