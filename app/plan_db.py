"""Counts behind the plan limits: own lists, shared lists, memberships and secret Santa groups.

A list counts as shared while it has a public link, an invite link, a member other than its owner
or a live e-mail invitation. Revoking all of them frees the slot.
"""

from __future__ import annotations

import json
from typing import Any, TypedDict

from app.db import _count, connect, get_user, utc_now
from app.rows import User


class Usage(TypedDict):
    own_lists: int
    shared_lists: int
    memberships: int
    santa_groups: int


_SHARED = """
(lists.share_token IS NOT NULL OR lists.short_code IS NOT NULL
 OR lists.invite_editor_code IS NOT NULL OR lists.invite_viewer_code IS NOT NULL
 OR EXISTS (SELECT 1 FROM list_members AS m WHERE m.list_id = lists.id AND m.role != 'owner')
 OR EXISTS (
   SELECT 1 FROM email_invites AS e
   WHERE e.list_id = lists.id AND e.status IN ('pending', 'failed') AND e.expires_at > ?
 ))
"""


def owned_list_ids(user_id: str) -> list[str]:
    """The account's own lists, oldest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id FROM lists WHERE user_id = ? ORDER BY created_at, id",
            (user_id,),
        ).fetchall()
    return [row["id"] for row in rows]


def own_list_count(user_id: str) -> int:
    with connect() as conn:
        return _count(conn.execute("SELECT COUNT(*) AS n FROM lists WHERE user_id = ?", (user_id,)).fetchone())


def shared_list_ids(user_id: str) -> set[str]:
    with connect() as conn:
        rows = conn.execute(
            f"SELECT lists.id FROM lists WHERE lists.user_id = ? AND {_SHARED}",
            (user_id, utc_now()),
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
    # A group stops counting once its event has happened, or when it is deleted or expires.
    return _count(
        conn.execute(
            """
            SELECT COUNT(*) AS n FROM santa_groups
            WHERE owner_id = ? AND delete_after > ? AND (event_at IS NULL OR event_at > ?)
            """,
            (owner_id, now, now),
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
