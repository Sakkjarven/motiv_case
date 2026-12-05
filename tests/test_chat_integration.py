import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx

from agent import main
from agent.intent_classifier import IntentClassifier
from test_billing_domain import profile, offer


class ChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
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
        _, events, calls = await self.request({'message': 'Соедините с оператором'}, profile())
        self.assertEqual(events[-1]['type'], 'handoff')
        self.assertEqual(calls, ['GET /profile'])

    async def test_message_and_topic_are_mutually_exclusive(self):
        r, _, calls = await self.request({'message': 'Баланс', 'topic': 'internet'}, profile())
        self.assertEqual(r.status_code, 422)
        self.assertEqual(calls, [])
