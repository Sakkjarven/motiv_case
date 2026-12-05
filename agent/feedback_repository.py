"""SQLite adapter for answer feedback, independent of HTTP and model providers."""
from __future__ import annotations

import time
from dataclasses import dataclass

if __package__:
    from .db import Database
    from .redaction import sanitize_replika
else:
    from db import Database
    from redaction import sanitize_replika


@dataclass(frozen=True)
class FeedbackCommand:
    rating: str
    reason: str | None = None
    comment: str = ""


class SqliteFeedbackRepository:
    def __init__(self, db: Database):
        self.db = db

    async def save(self, owner_id: str, conversation_id: str, response_id: str, body: FeedbackCommand):
        reason = body.reason if body.rating == "dislike" else None
        comment = sanitize_replika(body.comment)[:2048] if body.rating == "dislike" else ""

        def write(conn):
            target = conn.execute(
                "SELECT t.outcome FROM response_turns t JOIN conversations c ON c.id = t.conversation_id"
                " WHERE t.id = ? AND c.id = ? AND c.owner_id = ?",
                (response_id, conversation_id, owner_id),
            ).fetchone()
            if target is None:
                return None
            if target["outcome"] != "answered":
                return False
            now = time.time()
            conn.execute(
                "INSERT INTO response_feedback (response_id, rating, reason, comment, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(response_id) DO UPDATE SET"
                " rating=excluded.rating, reason=excluded.reason, comment=excluded.comment,"
                " updated_at=excluded.updated_at",
                (response_id, body.rating, reason, comment, now, now),
            )
            return {"response_id": response_id, "rating": body.rating, "reason": reason, "comment": comment}

        return await self.db.transaction(write)


