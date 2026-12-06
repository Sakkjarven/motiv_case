"""Regressions for silent LLM fallbacks: no generic CLARIFY on supported phrases."""
import time
from contextlib import asynccontextmanager

import pytest

from agent.answer_composer import compose_answer
from agent.dialog_contracts import EvidenceBundle, TurnContext, TurnInput
from agent.dialog_turn import CLARIFY, DialogPorts, _validate_model, run_turn, understand
from agent.intent_classifier import Intent
from agent.model_client import ModelError


async def unavailable(*_args, **_kwargs):
    raise ModelError("unavailable", "Fixture: model unavailable")


class Dialog:
    def __init__(self):
        self.context = TurnContext()
        self.reads = []

    async def say(self, text):
        @asynccontextmanager
        async def open_reads():
            yield object()

        async def collect(understanding, context, *, stand, now):
            self.reads.append(understanding.requests)
            return EvidenceBundle()

        result = await run_turn(
            TurnInput(text=text, context=self.context),
            ports=DialogPorts(unavailable, collect, compose_answer),
            open_reads=open_reads, trusted_context=True,
        )
        self.context = result.context
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "scope", "act"), [
    ("Приветэ", "motiv", "social"),
    ("гитлер", "off_topic", "off_topic"),
])
async def test_typo_greeting_and_off_topic_resolve_without_model(text, scope, act):
    result = await understand(
        TurnInput(text=text, context=TurnContext()), model=unavailable,
        deadline=time.monotonic() + 1,
    )
    assert (result.scope, result.act) == (scope, act)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "со связью беда, дозвониться не могу",
    "связь хуйня",
])
async def test_free_form_connection_complaints_resolve_locally(text):
    result = await understand(
        TurnInput(text=text, context=TurnContext()), model=unavailable,
        deadline=time.monotonic() + 1,
    )
    assert result.requests
    assert result.requests[0].topic in {"connection", "calls"}
    assert result.requests[0].intent == Intent.NO_CONNECTION


@pytest.mark.asyncio
async def test_dead_model_never_shows_the_generic_clarify_for_supported_phrases():
    for text in ("Приветэ", "со связью беда, дозвониться не могу", "связь хуйня", "гитлер"):
        result = await Dialog().say(text)
        assert CLARIFY not in result.events[0]["text"], text


@pytest.mark.asyncio
async def test_topic_choice_after_degraded_clarify_does_not_loop():
    dialog = Dialog()
    first = await dialog.say("юлщззаулщьофывлзоьаыьлфаьалвьщльай")
    assert CLARIFY not in first.events[0]["text"]
    assert dialog.context.pending and dialog.context.pending.kind == "topic"
    second = await dialog.say("связь")
    assert CLARIFY not in second.events[0]["text"]


def test_model_json_fence_and_missing_requests_are_accepted():
    turn = TurnInput(text="привет", context=TurnContext())
    fenced = _validate_model('```json\n{"scope":"motiv","act":"social"}\n```', turn)
    assert fenced.act == "social"
    assert fenced.requests == []
    unclear = _validate_model('{"scope":"unclear","intents":[]}', turn)
    assert (unclear.scope, unclear.act) == ("motiv", "new_request")
