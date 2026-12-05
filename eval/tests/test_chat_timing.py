"""Synthetic SSE timing: first visible status and full turn time are measured separately.

Runs entirely in-process (no live stand, no model key). The ASGI application is
driven directly so every ``http.response.body`` chunk is timestamped as the
server emits it; a slow stand read proves the first status is not delayed by
dependencies.
"""
from __future__ import annotations

import asyncio
import json
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from agent import main
from agent.db import Database
from agent.intent_classifier import IntentClassifier


def profile() -> dict:
    return {
        "regional_restriction": False,
        "billing": {
            "balance": [{"sum": "120.00"}],
            "resourcePack": [{"unit_name": "Гб", "volume": "12.5"}],
            "services": {"service": [{"id": 1244, "is_blocked": False}], "ownTariffService": []},
        },
        "roaming": {"tariff": {"constructor": {"abon": "313"}}},
        "available_services": [],
        "payment_limit": {"left_rub": "15000.00"},
    }


class FakeStand:
    async def token_password(self, username, password):
        return SimpleNamespace(access_token=f"token-{username}", refresh_token=None, expires_in=600)

    async def get_profile(self, token):
        return SimpleNamespace(owner_id=token.removeprefix("token-"))


async def asgi_turn(app, payload: dict, delay: float) -> dict:
    """Run one POST /chat through the ASGI app and timestamp body chunks."""
    started = time.monotonic()
    first = None
    body = bytearray()
    request_sent = False
    disconnected = asyncio.Event()

    async def receive() -> dict:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}
        # Block until the response is complete: an early http.disconnect makes
        # Starlette cancel the streaming generator mid-turn.
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        nonlocal first
        if message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk and first is None:
                first = (time.monotonic() - started) * 1000
            body.extend(chunk)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/chat",
        "raw_path": b"/chat",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"localhost"),
            (b"authorization", b"Bearer test-token"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("localhost", 80),
    }
    await app(scope, receive, send)
    disconnected.set()
    events = [json.loads(line[6:]) for line in body.decode().splitlines() if line.startswith("data: ")]
    return {
        "first_event_ms": first,
        "total_ms": (time.monotonic() - started) * 1000,
        "events": events,
        "expected_delay_ms": delay * 1000,
    }


class SyntheticTimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_status_is_not_blocked_by_slow_stand_read(self):
        delay = 0.15

        class Reader:
            async def read_profile(self):
                await asyncio.sleep(delay)
                return profile()

            async def search_kb(self, _topic):
                return []

        @asynccontextmanager
        async def open_reads(*_args, **_kwargs):
            yield Reader()

        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "timing.db")
            app = main.create_app(stand=FakeStand(), db=database, cookie_secure=False)
            try:
                with patch.object(main, "open_stand_reads", open_reads), patch.object(
                    main, "classifier", IntentClassifier(use_llm=False),
                ):
                    result = await asgi_turn(app, {"message": "Проверь баланс"}, delay)
            finally:
                database.close()

        self.assertIsNotNone(result["first_event_ms"])
        self.assertEqual(result["events"][0]["type"], "status")
        self.assertLess(result["first_event_ms"], result["expected_delay_ms"],
                        "first status must not wait for the stand read")
        self.assertGreaterEqual(result["total_ms"], result["expected_delay_ms"] * 0.8)
        self.assertGreater(result["total_ms"], result["first_event_ms"])
        self.assertTrue(any(event["type"] == "card" for event in result["events"]))

    async def test_off_topic_has_no_dependency_and_no_stand_read(self):
        calls = []

        @asynccontextmanager
        async def open_reads(*_args, **_kwargs):
            calls.append(True)
            class Reader:
                async def read_profile(self):
                    return profile()
                async def search_kb(self, _topic):
                    return []
            yield Reader()

        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "timing-offtopic.db")
            app = main.create_app(stand=FakeStand(), db=database, cookie_secure=False)
            try:
                with patch.object(main, "open_stand_reads", open_reads), patch.object(
                    main, "classifier", IntentClassifier(use_llm=False),
                ):
                    result = await asgi_turn(app, {"message": "Посоветуй рецепт борща"}, 0.0)
            finally:
                database.close()

        self.assertEqual(calls, [])
        self.assertEqual(result["events"][0]["type"], "status")
        self.assertTrue(any(event["type"] == "message" for event in result["events"]))
