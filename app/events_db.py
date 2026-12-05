"""The `events` table: what every kind of event shares. Each kind keeps the rest in its own table
under the same `id`, which cascades from here, so deleting an event deletes everything in it.

Writes take the caller's connection, so a kind creates its event and its own row in one transaction.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.db import connect, utc_now
from app.rows import EventKind, EventRow

Row = Any

# Columns a kind may change after creation.
_EDITABLE = {"title", "starts_at", "delete_after", "category", "custom_label"}


def row_to_event(row: Row) -> EventRow:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "category": row["category"],
        "custom_label": row["custom_label"],
        "owner_id": row["owner_id"],
        "title": row["title"],
        "starts_at": row["starts_at"],
        "delete_after": row["delete_after"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def insert_event(
    conn: Any,
    event_id: str,
    kind: EventKind,
    owner_id: str,
    title: str,
    starts_at: str | None,
    delete_after: str,
    now: str,
    *,
    category: str | None = None,
    custom_label: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO events (
          id, kind, category, custom_label, owner_id, title, starts_at, delete_after, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_id, kind, category, custom_label, owner_id, title, starts_at, delete_after, now, now),
    )


def update_event(conn: Any, event_id: str, changes: Mapping[str, Any], now: str) -> None:
    sets = {key: value for key, value in changes.items() if key in _EDITABLE}
    if not sets:
        return
    assignments = ", ".join(f"{key} = ?" for key in sets)
    conn.execute(f"UPDATE events SET {assignments}, updated_at = ? WHERE id = ?", (*sets.values(), now, event_id))


def delete_event(event_id: str, owner_id: str, kind: EventKind) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "DELETE FROM events WHERE id = ? AND owner_id = ? AND kind = ?", (event_id, owner_id, kind)
        )
        return cursor.rowcount > 0


def delete_expired(now: str, kind: EventKind, *, batch: int = 500) -> int:
    """Deletes events of `kind` past `delete_after`, in batches; their own rows cascade."""
    deleted = 0
    while True:
        with connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM events WHERE id IN (
                  SELECT id FROM events WHERE kind = ? AND delete_after <= ? ORDER BY delete_after LIMIT ?
                )
                """,
                (kind, now, batch),
            )
            count = cursor.rowcount
        deleted += max(count, 0)
        if count < batch:
            return deleted


def owned_live(owner_id: str) -> list[EventRow]:
    """Every live event the account organizes, of any kind."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE owner_id = ? AND delete_after > ? ORDER BY created_at DESC",
            (owner_id, utc_now()),
        ).fetchall()
    return [row_to_event(row) for row in rows]


def live_by_ids(event_ids: list[str]) -> list[EventRow]:
    if not event_ids:
        return []
    marks = ", ".join("?" for _ in event_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM events WHERE id IN ({marks}) AND delete_after > ?",
            (*event_ids, utc_now()),
        ).fetchall()
    return [row_to_event(row) for row in rows]
