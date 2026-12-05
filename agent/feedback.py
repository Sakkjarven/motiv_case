"""Owner-scoped feedback on a persisted final answer; no LLM or stand calls."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from .feedback_repository import FeedbackCommand, SqliteFeedbackRepository
    from .session_routes import check_csrf, require_session
else:
    from feedback_repository import FeedbackCommand, SqliteFeedbackRepository
    from session_routes import check_csrf, require_session


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rating: Literal["like", "dislike"]
    reason: Literal["incorrect", "irrelevant", "unclear", "other"] | None = None
    comment: str = Field(default="", max_length=2048)


router = APIRouter(prefix="/conversations", tags=["feedback"])


@router.post("/{conversation_id}/responses/{response_id}/feedback")
async def rate_response(conversation_id: str, response_id: str, body: FeedbackIn, request: Request):
    check_csrf(request)
    session = await require_session(request)
    result = await request.app.state.feedback.save(session.owner_id, conversation_id, response_id, FeedbackCommand(**body.model_dump()))
    if result is None:
        raise HTTPException(status_code=404, detail="Ответ не найден")
    if result is False:
        raise HTTPException(status_code=409, detail="Этот ответ не предназначен для оценки")
    return result
