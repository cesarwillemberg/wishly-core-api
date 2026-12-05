"""Data of the custom events: `events` + `event_pages` + the kind's own table, and their guests.

Reads that a page or a guest makes filter `events.delete_after > now`, so an expired event is gone
everywhere even before the daily cleanup deletes its rows.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import uuid4

from app import events_db
from app.custom_event_rules import name_key
from app.db import _count, connect, list_items, utc_now
from app.event_kinds import KINDS, KindDef
from app.rows import CustomKind, EventGuest, EventPage, GuestAnswer, Item

Row = Any

CUSTOM_KINDS: tuple[CustomKind, ...] = tuple(KINDS)
_KIND_MARKS = ", ".join(f"'{kind}'" for kind in CUSTOM_KINDS)

_PAGE = f"""
event_pages.*, events.kind AS kind, events.custom_label AS custom_label, events.owner_id AS owner_id,
events.title AS title, events.starts_at AS starts_at, events.delete_after AS delete_after,
events.created_at AS created_at
FROM event_pages JOIN events ON events.id = event_pages.id AND events.kind IN ({_KIND_MARKS})
"""

# Columns of `event_pages` a route may change, besides `status`.
PAGE_COLUMNS = frozenset(
    {
        "location",
        "description",
        "list_id",
        "show_guests",
        "show_messages",
        "email_digest",
        "pix_key",
        "pix_name",
        "pix_city",
        "closed_at",
    }
)
_FLAGS = ("show_guests", "show_messages", "email_digest")


def _details(conn: Any, kind: KindDef, event_id: str) -> dict[str, Any]:
    if kind.table is None:
        return {}
    row = conn.execute(f"SELECT * FROM {kind.table} WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        return {field: None for field in kind.fields}
    return {field: row[field] for field in kind.fields}


def _row_to_page(conn: Any, row: Row) -> EventPage:
    kind = KINDS[row["kind"]]
    return {
        "id": row["id"],
        "kind": kind.kind,
        "custom_label": row["custom_label"],
        "owner_id": row["owner_id"],
        "title": row["title"],
        "starts_at": row["starts_at"],
        "delete_after": row["delete_after"],
        "created_at": row["created_at"],
        "slug": row["slug"],
        "status": "published" if row["status"] == "published" else "draft",
        "published_at": row["published_at"],
        "closed_at": row["closed_at"],
        "location": row["location"],
        "description": row["description"],
        "list_id": row["list_id"],
        "show_guests": bool(row["show_guests"]),
        "show_messages": bool(row["show_messages"]),
        "email_digest": bool(row["email_digest"]),
        "digest_sent_at": row["digest_sent_at"],
        "pix_key": row["pix_key"],
        "pix_name": row["pix_name"],
        "pix_city": row["pix_city"],
        "updated_at": row["updated_at"],
        "details": _details(conn, kind, row["id"]),
    }


def slug_taken(slug: str) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM event_pages WHERE slug = ?", (slug,)).fetchone() is not None


def draft_count(owner_id: str) -> int:
    with connect() as conn:
        return _count(
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM event_pages JOIN events ON events.id = event_pages.id
                WHERE events.owner_id = ? AND event_pages.status = 'draft' AND events.delete_after > ?
                """,
                (owner_id, utc_now()),
            ).fetchone()
        )


def _write_details(conn: Any, kind: KindDef, event_id: str, details: Mapping[str, Any], *, insert: bool) -> None:
    if kind.table is None or not kind.fields:
        return
    if insert:
        columns = ", ".join(("id", *kind.fields))
        marks = ", ".join("?" for _ in range(len(kind.fields) + 1))
        conn.execute(
            f"INSERT INTO {kind.table} ({columns}) VALUES ({marks})",
            (event_id, *(details.get(field) for field in kind.fields)),
        )
        return
    assignments = ", ".join(f"{field} = ?" for field in kind.fields)
    conn.execute(
        f"UPDATE {kind.table} SET {assignments} WHERE id = ?",
        (*(details.get(field) for field in kind.fields), event_id),
    )


def _flags(values: Mapping[str, Any]) -> dict[str, Any]:
    return {key: (1 if value else 0) if key in _FLAGS else value for key, value in values.items()}


def create(
    owner_id: str,
    kind: KindDef,
    *,
    slug: str,
    title: str,
    custom_label: str | None,
    starts_at: str | None,
    published: bool,
    delete_after: str,
    page: Mapping[str, Any],
    details: Mapping[str, Any],
    now: str,
) -> EventPage:
    event_id = str(uuid4())
    with connect() as conn:
        events_db.insert_event(
            conn,
            event_id,
            kind.kind,
            owner_id,
            title,
            starts_at,
            delete_after,
            now,
            category=kind.kind,
            custom_label=custom_label,
        )
        values = _flags({key: value for key, value in page.items() if key in PAGE_COLUMNS})
        columns = ["id", "slug", "status", "published_at", "updated_at", *values]
        params = [event_id, slug, "published" if published else "draft", now if published else None, now]
        params.extend(values.values())
        marks = ", ".join("?" for _ in columns)
        conn.execute(f"INSERT INTO event_pages ({', '.join(columns)}) VALUES ({marks})", tuple(params))
        _write_details(conn, kind, event_id, details, insert=True)
    found = page_for_owner(event_id, owner_id)
    assert found is not None
    return found


def page_for_owner(event_id: str, owner_id: str) -> EventPage | None:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {_PAGE} WHERE event_pages.id = ? AND events.owner_id = ? AND events.delete_after > ?",
            (event_id, owner_id, utc_now()),
        ).fetchone()
        return _row_to_page(conn, row) if row else None


def published_by_slug(slug: str) -> EventPage | None:
    """A live, published page. A draft answers like a missing one."""
    with connect() as conn:
        row = conn.execute(
            f"""
            SELECT {_PAGE}
            WHERE event_pages.slug = ? AND event_pages.status = 'published' AND events.delete_after > ?
            """,
            (slug, utc_now()),
        ).fetchone()
        return _row_to_page(conn, row) if row else None


def pages_by_ids(event_ids: Sequence[str]) -> dict[str, EventPage]:
    if not event_ids:
        return {}
    marks = ", ".join("?" for _ in event_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {_PAGE} WHERE event_pages.id IN ({marks}) AND events.delete_after > ?",
            (*event_ids, utc_now()),
        ).fetchall()
        return {row["id"]: _row_to_page(conn, row) for row in rows}


def update(
    page: EventPage,
    *,
    event: Mapping[str, Any],
    columns: Mapping[str, Any],
    details: Mapping[str, Any] | None,
) -> None:
    """`event` goes to `events` (title, starts_at, delete_after, custom_label), `columns` to `event_pages`."""
    now = utc_now()
    values = _flags({key: value for key, value in columns.items() if key in PAGE_COLUMNS})
    with connect() as conn:
        events_db.update_event(conn, page["id"], event, now)
        assignments = "".join(f"{key} = ?, " for key in values)
        conn.execute(
            f"UPDATE event_pages SET {assignments}updated_at = ? WHERE id = ?", (*values.values(), now, page["id"])
        )
        if details is not None:
            _write_details(conn, KINDS[page["kind"]], page["id"], details, insert=False)


def publish(event_id: str, delete_after: str) -> bool:
    """Publishes a draft. False when it was already published (a repeated webhook, say)."""
    now = utc_now()
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE event_pages SET status = 'published', published_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'draft'",
            (now, now, event_id),
        )
        if cursor.rowcount <= 0:
            return False
        events_db.update_event(conn, event_id, {"delete_after": delete_after}, now)
        return True


def extend_passes(event_id: str, expires_at: str) -> None:
    """A pass lasts as long as its event: a new date moves it along."""
    with connect() as conn:
        conn.execute(
            "UPDATE event_passes SET expires_at = ? WHERE kind = 'event' AND target_id = ? AND expires_at > ?",
            (expires_at, event_id, utc_now()),
        )


def delete(event_id: str, owner_id: str, kind: CustomKind) -> bool:
    return events_db.delete_event(event_id, owner_id, kind)


def delete_expired(now: str) -> int:
    return sum(events_db.delete_expired(now, kind) for kind in CUSTOM_KINDS)


def owned_list_ids(owner_id: str) -> set[str]:
    with connect() as conn:
        rows = conn.execute("SELECT id FROM lists WHERE user_id = ?", (owner_id,)).fetchall()
    return {row["id"] for row in rows}


def list_summary(list_id: str) -> tuple[str, int] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT name, (SELECT COUNT(*) FROM items WHERE items.list_id = lists.id) AS n FROM lists WHERE id = ?",
            (list_id,),
        ).fetchone()
    return (row["name"], int(row["n"])) if row else None


def linked_list(list_id: str) -> tuple[str, bool, list[Item]] | None:
    """Name, whether reservations are on, and the items still to buy, in the list's manual order."""
    with connect() as conn:
        row = conn.execute("SELECT name, reservations_enabled FROM lists WHERE id = ?", (list_id,)).fetchone()
    if row is None:
        return None
    items = [item for item in list_items(list_id) if not item["purchased"]]
    items.sort(key=lambda item: (item["position"], item["created_at"]))
    enabled = row["reservations_enabled"]
    return row["name"], enabled is None or bool(enabled), items


def item_on_page(page: EventPage, item_id: str) -> Item | None:
    if not page["list_id"]:
        return None
    found = linked_list(page["list_id"])
    if found is None:
        return None
    return next((item for item in found[2] if item["id"] == item_id), None)


# --- Guests ---


def _row_to_guest(row: Row) -> EventGuest:
    answer: GuestAnswer = row["answer"] if row["answer"] in ("going", "maybe", "not_going") else "going"
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "name": row["name"],
        "name_key": row["name_key"],
        "answer": answer,
        "message": row["message"],
        "message_at": row["message_at"],
        "token_hash": row["token_hash"],
        "user_id": row["user_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def guests(event_id: str) -> list[EventGuest]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM event_guests WHERE event_id = ? ORDER BY created_at, name_key", (event_id,)
        ).fetchall()
    return [_row_to_guest(row) for row in rows]


def guest_count(event_id: str) -> int:
    with connect() as conn:
        return _count(conn.execute("SELECT COUNT(*) AS n FROM event_guests WHERE event_id = ?", (event_id,)).fetchone())


def answer_counts(event_ids: Sequence[str]) -> dict[str, dict[str, int]]:
    if not event_ids:
        return {}
    marks = ", ".join("?" for _ in event_ids)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT event_id, answer, COUNT(*) AS n FROM event_guests
            WHERE event_id IN ({marks}) GROUP BY event_id, answer
            """,
            tuple(event_ids),
        ).fetchall()
    found: dict[str, dict[str, int]] = {event_id: {"going": 0, "maybe": 0, "not_going": 0} for event_id in event_ids}
    for row in rows:
        if row["answer"] in found[row["event_id"]]:
            found[row["event_id"]][row["answer"]] = int(row["n"])
    return found


def guest(event_id: str, guest_id: str) -> EventGuest | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM event_guests WHERE id = ? AND event_id = ?", (guest_id, event_id)).fetchone()
    return _row_to_guest(row) if row else None


def guest_by_token(event_id: str, digest: str) -> EventGuest | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM event_guests WHERE event_id = ? AND token_hash = ?", (event_id, digest)
        ).fetchone()
    return _row_to_guest(row) if row else None


def guest_by_account(event_id: str, user_id: str) -> EventGuest | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM event_guests WHERE event_id = ? AND user_id = ?", (event_id, user_id)
        ).fetchone()
    return _row_to_guest(row) if row else None


def name_taken(event_id: str, name: str, *, except_id: str | None = None) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM event_guests WHERE event_id = ? AND name_key = ?", (event_id, name_key(name))
        ).fetchone()
    return row is not None and row["id"] != except_id


def add_guest(
    event_id: str,
    name: str,
    answer: GuestAnswer,
    message: str | None,
    *,
    token_hash: str | None,
    user_id: str | None,
) -> str:
    guest_id = str(uuid4())
    now = utc_now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO event_guests (
              id, event_id, name, name_key, answer, message, message_at, token_hash, user_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guest_id,
                event_id,
                name,
                name_key(name),
                answer,
                message,
                now if message else None,
                token_hash,
                user_id,
                now,
                now,
            ),
        )
    return guest_id


def update_guest(guest_id: str, changes: Mapping[str, Any]) -> None:
    sets = dict(changes)
    if "name" in sets:
        sets["name_key"] = name_key(sets["name"])
    now = utc_now()
    if "message" in sets:
        sets["message_at"] = now if sets["message"] else None
    if not sets:
        return
    assignments = "".join(f"{key} = ?, " for key in sets)
    with connect() as conn:
        conn.execute(
            f"UPDATE event_guests SET {assignments}updated_at = ? WHERE id = ?", (*sets.values(), now, guest_id)
        )


def clear_message(event_id: str, guest_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE event_guests SET message = NULL, message_at = NULL WHERE id = ? AND event_id = ?",
            (guest_id, event_id),
        )
        return cursor.rowcount > 0


def delete_guest(event_id: str, guest_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute("DELETE FROM event_guests WHERE id = ? AND event_id = ?", (guest_id, event_id))
        return cursor.rowcount > 0


def tie_token_to_account(guest_id: str, digest: str, user_id: str) -> bool:
    """Trades the guest's token for the account. The token stops working."""
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE event_guests SET user_id = ?, token_hash = NULL, updated_at = ?
            WHERE id = ? AND token_hash = ? AND user_id IS NULL
            """,
            (user_id, utc_now(), guest_id, digest),
        )
        return cursor.rowcount > 0


def participations(kind: CustomKind, user_id: str) -> list[str]:
    """Live published events of `kind` where the account answered."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT g.event_id FROM event_guests AS g
            JOIN events ON events.id = g.event_id
            JOIN event_pages ON event_pages.id = g.event_id
            WHERE g.user_id = ? AND events.kind = ? AND event_pages.status = 'published' AND events.delete_after > ?
            """,
            (user_id, kind, utc_now()),
        ).fetchall()
    return [row["event_id"] for row in rows]


def guests_of_account(user_id: str, event_ids: Sequence[str]) -> dict[str, EventGuest]:
    if not event_ids:
        return {}
    marks = ", ".join("?" for _ in event_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM event_guests WHERE user_id = ? AND event_id IN ({marks})", (user_id, *event_ids)
        ).fetchall()
    return {row["event_id"]: _row_to_guest(row) for row in rows}


# --- Daily e-mail summary ---


def digest_due(batch: int) -> list[tuple[EventPage, str, list[EventGuest]]]:
    """Published live events with the summary on and answers changed since the last summary,
    with the owner's e-mail and those guests."""
    now = utc_now()
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT {_PAGE}
            WHERE event_pages.status = 'published' AND event_pages.email_digest = 1 AND events.delete_after > ?
              AND EXISTS (
                SELECT 1 FROM event_guests AS g WHERE g.event_id = event_pages.id
                  AND g.updated_at > COALESCE(event_pages.digest_sent_at, event_pages.published_at, '')
              )
            ORDER BY event_pages.id
            LIMIT ?
            """,
            (now, batch),
        ).fetchall()
        pages = [_row_to_page(conn, row) for row in rows]
        found: list[tuple[EventPage, str, list[EventGuest]]] = []
        for page in pages:
            owner = conn.execute("SELECT email FROM users WHERE id = ?", (page["owner_id"],)).fetchone()
            if owner is None:
                continue
            since = page["digest_sent_at"] or page["published_at"] or ""
            news = conn.execute(
                "SELECT * FROM event_guests WHERE event_id = ? AND updated_at > ? ORDER BY updated_at",
                (page["id"], since),
            ).fetchall()
            found.append((page, owner["email"], [_row_to_guest(row) for row in news]))
    return found


def mark_digest_sent(event_id: str, moment: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE event_pages SET digest_sent_at = ? WHERE id = ?", (moment, event_id))


def set_email_digest(event_id: str, enabled: bool) -> bool:
    with connect() as conn:
        cursor = conn.execute("UPDATE event_pages SET email_digest = ? WHERE id = ?", (1 if enabled else 0, event_id))
        return cursor.rowcount > 0


def event_exists(event_id: str) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM event_pages WHERE id = ?", (event_id,)).fetchone() is not None
