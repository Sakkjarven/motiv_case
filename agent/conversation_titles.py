"""Default titles for conversations with a saved user message."""
import sqlite3

if __package__:
    from .redaction import sanitize_context_text
else:
    from redaction import sanitize_context_text

DEFAULT_TITLE = "Новый чат"
TITLE_LIMIT = 70


def assign_title(conn: sqlite3.Connection, owner_id: str, conversation_id: str) -> None:
    first = conn.execute(
        "SELECT m.content FROM conversations c JOIN messages m ON m.conversation_id = c.id"
        " WHERE c.id = ? AND c.owner_id = ? AND c.title = '' AND m.role = 'user'"
        " ORDER BY m.seq LIMIT 1",
        (conversation_id, owner_id),
    ).fetchone()
    if first is None:
        return

    text = " ".join(sanitize_context_text(first["content"], len(first["content"])).split())
    base = text if len(text) <= TITLE_LIMIT else text[:TITLE_LIMIT - 1].rstrip() + "…"
    title = base
    number = 1
    while title == DEFAULT_TITLE or conn.execute(
        "SELECT 1 FROM conversations WHERE owner_id = ? AND title = ?", (owner_id, title),
    ).fetchone():
        number += 1
        suffix = f" ({number})"
        title = base[:TITLE_LIMIT - len(suffix)].rstrip() + suffix

    conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))


def migrate_default_titles(conn: sqlite3.Connection) -> None:
    """Replace the old placeholder with an empty title reserved for automatic naming."""
    conn.execute("UPDATE conversations SET title = '' WHERE title = ?", (DEFAULT_TITLE,))
    rows = conn.execute(
        "SELECT id, owner_id FROM conversations WHERE title = '' ORDER BY created_at, id",
    ).fetchall()
    for row in rows:
        assign_title(conn, row["owner_id"], row["id"])
