"""Card/answer regressions without an HTTP server or model provider."""
import unittest
from datetime import datetime, timedelta, timezone

from agent.chat_scenarios import charge_events, internet_events, payment_event
from test_billing_domain import profile


class ChatCardTests(unittest.TestCase):
    def test_subscription_amount_is_exact_and_is_only_a_proposal(self):
        p = profile()
        p['billing']['resourcePack'][0]['volume'] = 0
        p['roaming']['status_id'] = 3
        events, _ = internet_events(p)
        buttons = [b for e in events for b in e.get('buttons', [])]
        self.assertEqual(next(b['amount'] for b in buttons if b['kind'] == 'topup'), 193.01)

    def test_missing_data_is_not_a_completed_answer(self):
        p = profile()
        del p['regional_restriction']
        events, _ = internet_events(p)
        self.assertEqual(events[0]['outcome'], 'needs_input')
        self.assertFalse(any(b['kind'] == 'topup' for e in events for b in e.get('buttons', [])))

    def test_slow_internet_requests_context_without_claiming_to_measure_speed(self):
        events, _ = internet_events(profile(), slow=True)
        self.assertTrue(any(e.get('outcome') == 'needs_input' for e in events))
        self.assertNotIn('APN', '\n'.join(e.get('text', '') for e in events))

    def test_charges_for_today_do_not_include_yesterday(self):
        today = datetime.now(timezone(timedelta(hours=5))).replace(tzinfo=None)
        yesterday = today - timedelta(days=1)
        p = profile()
        p['detalization'] = {'operations': [
            {'date': today.isoformat(timespec='seconds'), 'price': '12.34', 'type': 'fee', 'name': 'Today service'},
            {'date': yesterday.isoformat(timespec='seconds'), 'price': '56.78', 'type': 'fee', 'name': 'Yesterday service'},
        ]}
        text = '\n'.join(e.get('text', '') for e in charge_events(p, 'списания сегодня'))
        self.assertIn('12,34', text)
        self.assertNotIn('56,78', text)

    def test_payment_uses_latest_confirmed_record(self):
        p = profile()
        p['billing']['payment'] = [
            {'date': '(01.12.26)', 'sum': '100', 'type': 'Older payment'},
            {'date': '(05.12.26)', 'sum': '321.45', 'type': 'Card'},
            {'date': 'broken', 'sum': '99999', 'type': 'Invalid'},
        ]
        answer = payment_event(p)['text']
        self.assertIn('321,45', answer)
        self.assertIn('05.12.2026', answer)
        self.assertNotIn('99999', answer)


if __name__ == '__main__':
    unittest.main()
