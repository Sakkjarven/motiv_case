"""Run real feedback storage without HTTP or an external stand."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from agent.db import Database
from agent.feedback_repository import FeedbackCommand, SqliteFeedbackRepository


class FeedbackStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / 'feedback.db')
        self.repo = SqliteFeedbackRepository(self.db)
        await self.db.execute("INSERT INTO conversations VALUES ('chat', 'owner', 'Chat', 1, 1)")
        await self.db.execute("INSERT INTO response_turns VALUES ('answer', 'chat', 1, 'answered', 1)")

    async def asyncTearDown(self):
        self.db.close()
        self.tmp.cleanup()

    async def test_upsert_and_redaction(self):
        await self.repo.save('owner', 'chat', 'answer', FeedbackCommand('like'))
        result = await self.repo.save('owner', 'chat', 'answer', FeedbackCommand(
            'dislike', 'unclear', 'Bearer secret-token-123'))
        self.assertNotIn('secret-token-123', result['comment'])
        rows = await self.db.query('SELECT * FROM response_feedback')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['reason'], 'unclear')
        self.assertGreaterEqual(rows[0]['updated_at'], rows[0]['created_at'])

    async def test_like_clears_negative_comment(self):
        await self.repo.save('owner', 'chat', 'answer', FeedbackCommand('dislike', 'other', 'Comment'))
        result = await self.repo.save('owner', 'chat', 'answer', FeedbackCommand('like'))
        self.assertIsNone(result['reason'])
        self.assertEqual(result['comment'], '')

    async def test_owner_and_conversation_must_both_match(self):
        for owner, chat, answer in [('other', 'chat', 'answer'), ('owner', 'other', 'answer'),
                                    ('owner', 'chat', 'missing')]:
            self.assertIsNone(await self.repo.save(owner, chat, answer, FeedbackCommand('like')))
        self.assertEqual(await self.db.query('SELECT * FROM response_feedback'), [])

    async def test_nonfinal_outcomes_cannot_be_rated(self):
        for outcome in ['needs_input', 'handoff', 'off_topic', 'boundary', 'error']:
            await self.db.execute('UPDATE response_turns SET outcome = ?', (outcome,))
            self.assertIs(await self.repo.save('owner', 'chat', 'answer', FeedbackCommand('like')), False)

    async def test_concurrent_retries_keep_one_row(self):
        await asyncio.gather(*(self.repo.save('owner', 'chat', 'answer', FeedbackCommand('like')) for _ in range(10)))
        self.assertEqual(len(await self.db.query('SELECT * FROM response_feedback')), 1)

    async def test_chat_deletion_cascades(self):
        await self.repo.save('owner', 'chat', 'answer', FeedbackCommand('like'))
        await self.db.execute("DELETE FROM conversations WHERE id = 'chat'")
        self.assertEqual(await self.db.query('SELECT * FROM response_turns'), [])
        self.assertEqual(await self.db.query('SELECT * FROM response_feedback'), [])

    async def test_transaction_rolls_back(self):
        def broken(conn):
            conn.execute("INSERT INTO response_feedback VALUES ('answer', 'like', NULL, '', 1, 1)")
            raise RuntimeError('failed')
        with self.assertRaises(RuntimeError):
            await self.db.transaction(broken)
        self.assertEqual(await self.db.query('SELECT * FROM response_feedback'), [])


if __name__ == '__main__':
    unittest.main()
