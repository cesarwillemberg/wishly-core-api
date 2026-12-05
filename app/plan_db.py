"""Counts behind the plan limits: own lists, shared lists, memberships and secret Santa groups.

A list counts as shared while it has a public link, an invite link, a member other than its owner
or a live e-mail invitation. Revoking all of them frees the slot. A list or a group with a live
event pass counts for nothing.
"""

from __future__ import annotations

import json
from typing import Any, Literal, TypedDict
from uuid import uuid4

from app.db import _count, connect, get_user, utc_now
from app.rows import User

# `event` publishes one custom event without Wishly Plus and keeps it editable.
PassKind = Literal["list", "santa", "event"]


class Usage(TypedDict):
    own_lists: int
    shared_lists: int
    memberships: int
    santa_groups: int


class EventPass(TypedDict):
    kind: PassKind
    target_id: str
    expires_at: str


_SHARED = """
(lists.share_token IS NOT NULL OR lists.short_code IS NOT NULL
 OR lists.invite_editor_code IS NOT NULL OR lists.invite_viewer_code IS NOT NULL
 OR EXISTS (SELECT 1 FROM list_members AS m WHERE m.list_id = lists.id AND m.role != 'owner')
 OR EXISTS (
   SELECT 1 FROM email_invites AS e
   WHERE e.list_id = lists.id AND e.status IN ('pending', 'failed') AND e.expires_at > ?
 ))
"""

# Takes one `?` (now). The alias `lists` must be in the query.
_NO_LIST_PASS = """
NOT EXISTS (
  SELECT 1 FROM event_passes AS p
  WHERE p.kind = 'list' AND p.target_id = lists.id AND p.expires_at > ?
)
"""


def owned_list_ids(user_id: str) -> list[str]:
    """The account's own lists without a pass, oldest first."""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT id FROM lists WHERE user_id = ? AND {_NO_LIST_PASS} ORDER BY created_at, id",
            (user_id, utc_now()),
        ).fetchall()
    return [row["id"] for row in rows]


def own_list_count(user_id: str) -> int:
    with connect() as conn:
        return _count(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM lists WHERE user_id = ? AND {_NO_LIST_PASS}", (user_id, utc_now())
            ).fetchone()
        )


def shared_list_ids(user_id: str) -> set[str]:
    now = utc_now()
    with connect() as conn:
        rows = conn.execute(
            f"SELECT lists.id FROM lists WHERE lists.user_id = ? AND {_SHARED} AND {_NO_LIST_PASS}",
            (user_id, now, now),
        ).fetchall()
    return {row["id"] for row in rows}


def is_shared(list_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(f"SELECT 1 FROM lists WHERE lists.id = ? AND {_SHARED}", (list_id, utc_now())).fetchone()
    return row is not None


def membership_ids(user_id: str) -> list[str]:
    """Lists of other people this account belongs to, in the order it joined them."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT list_id FROM list_members
            WHERE user_id = ? AND role != 'owner'
            ORDER BY created_at, list_id
            """,
            (user_id,),
        ).fetchall()
    return [row["list_id"] for row in rows]


def is_member(list_id: str, user_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?",
            (list_id, user_id),
        ).fetchone()
    return row is not None


def _active_santa(conn: Any, owner_id: str, now: str) -> int:
    # A group stops counting once its event has happened, when it is deleted or expires, or with a pass.
    return _count(
        conn.execute(
            """
            SELECT COUNT(*) AS n FROM events
            WHERE kind = 'secret_santa' AND owner_id = ? AND delete_after > ?
              AND (starts_at IS NULL OR starts_at > ?)
              AND NOT EXISTS (
                SELECT 1 FROM event_passes AS p
                WHERE p.kind = 'santa' AND p.target_id = events.id AND p.expires_at > ?
              )
            """,
            (owner_id, now, now, now),
        ).fetchone()
    )


def active_santa_count(owner_id: str) -> int:
    now = utc_now()
    with connect() as conn:
        return _active_santa(conn, owner_id, now)


def usage(user_id: str) -> Usage:
    return {
        "own_lists": own_list_count(user_id),
        "shared_lists": len(shared_list_ids(user_id)),
        "memberships": len(membership_ids(user_id)),
        "santa_groups": active_santa_count(user_id),
    }


def set_editable_lists(user_id: str, list_ids: list[str]) -> User | None:
    with connect() as conn:
        conn.execute("UPDATE users SET editable_lists = ? WHERE id = ?", (json.dumps(list_ids), user_id))
    return get_user(user_id)


# --- Event passes ---


def has_pass(kind: PassKind, target_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM event_passes WHERE kind = ? AND target_id = ? AND expires_at > ?",
            (kind, target_id, utc_now()),
        ).fetchone()
    return row is not None


def passed_targets(kind: PassKind, target_ids: list[str]) -> set[str]:
    if not target_ids:
        return set()
    marks = ", ".join("?" for _ in target_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT target_id FROM event_passes WHERE kind = ? AND expires_at > ? AND target_id IN ({marks})",
            (kind, utc_now(), *target_ids),
        ).fetchall()
    return {row["target_id"] for row in rows}


def passes_for(user_id: str) -> list[EventPass]:
    """The account's live passes, the one that lasts longest per target."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT kind, target_id, MAX(expires_at) AS expires_at FROM event_passes
            WHERE user_id = ? AND expires_at > ?
            GROUP BY kind, target_id
            ORDER BY MAX(expires_at)
            """,
            (user_id, utc_now()),
        ).fetchall()
    return [{"kind": row["kind"], "target_id": row["target_id"], "expires_at": row["expires_at"]} for row in rows]


def add_pass(user_id: str, kind: PassKind, target_id: str, session_id: str, expires_at: str) -> bool:
    """Records a paid pass once per Checkout session. False when this session was already recorded."""
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO event_passes (id, user_id, kind, target_id, stripe_session_id, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stripe_session_id) DO NOTHING
            """,
            (str(uuid4()), user_id, kind, target_id, session_id, utc_now(), expires_at),
        )
        return cursor.rowcount > 0
