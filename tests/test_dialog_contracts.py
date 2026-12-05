from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from agent.dialog_contracts import (
    AnswerInput,
    DraftAnswer,
    Fact,
    KnowledgeQuery,
    Pending,
    SaveTurn,
    TurnContext,
    TurnInput,
    Understanding,
)


def test_dialog_state_can_round_trip_through_storage():
    context = TurnContext(
        revision=1,
        pending=Pending(id="check_1", kind="apn_result", question="Проверка APN помогла?"),
        fact_refs=[
            Fact(
                id="balance",
                kind="balance",
                label="Баланс",
                display_value="120 ₽",
                source="profile",
                as_of=datetime(2026, 12, 5, tzinfo=timezone.utc),
            )
        ],
    )
    command = SaveTurn(
        owner_id="subscriber",
        conversation_id="dialog",
        revision=0,
        user_text="Нет интернета",
        assistant_text="Проверка APN помогла?",
        response_id="response_1",
        outcome="needs_input",
        context=context,
    )
    restored = SaveTurn.model_validate_json(command.model_dump_json())
    assert restored == command
    assert restored.context.pending.kind == "apn_result"
    assert command.revision == 0


def test_composer_ports_share_the_same_turn_and_fact_types():
    context = TurnContext()
    request = AnswerInput(
        turn=TurnInput(text="Сколько стоит мой тариф?", context=context),
        understanding=Understanding(scope="motiv", act="followup", requests=[]),
        fallback_text="Сейчас не удалось подтвердить стоимость тарифа.",
    )
    draft = DraftAnswer(text="Стоимость тарифа — {{subscription_fee}}.", article_ids=[])
    assert request.turn.context is context
    assert draft.handoff_summary is None


def test_roaming_followup_uses_the_shared_slot_and_intent_schema():
    decision = Understanding.model_validate({
        "scope": "motiv",
        "act": "followup",
        "requests": [{
            "topic": "roaming",
            "intent": "roaming",
            "refers_to": "trip_1",
            "slots": {
                "destination": "Турция",
                "charge_ordinal": None,
                "day": None,
                "symptom": None,
                "aspect": "calls",
                "service_name": None,
                "step_result": None,
            },
            "needs_articles": True,
        }],
    })
    request = decision.requests[0]
    assert request.intent.value == "roaming"
    assert request.slots.destination == "Турция"


@pytest.mark.parametrize("payload", [
    {"scope": "off_topic", "act": "followup", "requests": []},
    {"scope": "motiv", "act": "followup", "requests": [], "url": "https://example.invalid"},
])
def test_understanding_rejects_mismatched_scope_and_unknown_fields(payload):
    with pytest.raises(ValidationError):
        Understanding.model_validate(payload)


def test_kb_query_has_no_arbitrary_query_or_url_and_has_a_bounded_limit():
    query = KnowledgeQuery(topic="roaming", destination="Турция", aspect="calls", limit=3)
    assert query.destination == "Турция"
    with pytest.raises(ValidationError):
        KnowledgeQuery.model_validate({**query.model_dump(), "q": "raw text"})
    with pytest.raises(ValidationError):
        KnowledgeQuery.model_validate({**query.model_dump(), "limit": 6})
