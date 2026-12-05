"""Database operations for secret Santa groups (SQLite and Postgres, through `app.db.connect`).

A group is an event (`app/events_db.py`): owner, name, date, retention and creation time live in
`events`, the draw state in `santa_groups`, both under the same id. Reads join them back with the
old column names, so `SantaGroup` and every answer stay as they were.

Every read ignores a group whose `delete_after` has passed, so the retention date holds even
before the cleanup removes the rows.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import uuid4

from app import events_db
from app.db import connect, get_item, list_items, utc_now
from app.rows import EventKind, Item, SantaGroup, SantaParticipant, SantaWish
from app.santa_draw import DrawError, DrawResult, draw
from app.santa_rules import delete_after, name_key

Row = Any

KIND: EventKind = "secret_santa"

# A group row: the draw state plus the shared event columns under their old names.
_GROUP = """
santa_groups.*, events.owner_id AS owner_id, events.title AS name, events.starts_at AS event_at,
events.delete_after AS delete_after, events.created_at AS created_at
FROM santa_groups JOIN events ON events.id = santa_groups.id
"""


def row_to_group(row: Row) -> SantaGroup:
    return {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "slug": row["slug"],
        "name": row["name"],
        "event_at": row["event_at"],
        "budget_min_cents": row["budget_min_cents"],
        "budget_max_cents": row["budget_max_cents"],
        "allow_self_join": bool(row["allow_self_join"]),
        "avoid_reciprocal": bool(row["avoid_reciprocal"]),
        "status": "drawn" if row["status"] == "drawn" else "draft",
        "draw_version": int(row["draw_version"] or 0),
        "relaxed": bool(row["relaxed"]),
        "drawn_at": row["drawn_at"],
        "delete_after": row["delete_after"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def row_to_participant(row: Row) -> SantaParticipant:
    return {
        "id": row["id"],
        "group_id": row["group_id"],
        "name": row["name"],
        "name_key": row["name_key"],
        "claimed_at": row["claimed_at"],
        "token_hash": row["token_hash"],
        "email": row["email"],
        "email_consent_at": row["email_consent_at"],
        "wishlist_list_id": row["wishlist_list_id"],
        "first_viewed_at": row["first_viewed_at"],
        "viewed_version": int(row["viewed_version"] or 0),
        "created_at": row["created_at"],
        "user_id": row["user_id"],
    }


def slug_taken(slug: str) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM santa_groups WHERE slug = ?", (slug,)).fetchone() is not None


def _insert_participant(conn: Any, group_id: str, name: str, now: str) -> str:
    participant_id = str(uuid4())
    conn.execute(
        """
        INSERT INTO santa_participants (id, group_id, name, name_key, viewed_version, created_at)
        VALUES (?, ?, ?, ?, 0, ?)
        """,
        (participant_id, group_id, name, name_key(name), now),
    )
    return participant_id


def create_group(
    owner_id: str,
    slug: str,
    fields: Mapping[str, Any],
    names: Sequence[str],
    exclusions: Sequence[tuple[int, int]],
    organizer_index: int | None = None,
) -> SantaGroup:
    """Group, people and exclusions in one go. `exclusions` are (giver, receiver) indexes in `names`.

    `organizer_index` is the person who is the organizer: tied to their account and counted as joined.
    """
    now = utc_now()
    group_id = str(uuid4())
    with connect() as conn:
        events_db.insert_event(
            conn,
            group_id,
            KIND,
            owner_id,
            fields["name"],
            fields.get("event_at"),
            delete_after(fields.get("event_at"), now),
            now,
        )
        conn.execute(
            """
            INSERT INTO santa_groups (
              id, slug, budget_min_cents, budget_max_cents, allow_self_join,
              avoid_reciprocal, status, draw_version, relaxed, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'draft', 0, 0, ?)
            """,
            (
                group_id,
                slug,
                fields.get("budget_min_cents"),
                fields.get("budget_max_cents"),
                1 if fields.get("allow_self_join", True) else 0,
                1 if fields.get("avoid_reciprocal") else 0,
                now,
            ),
        )
        ids = [_insert_participant(conn, group_id, name, now) for name in names]
        if organizer_index is not None:
            conn.execute(
                "UPDATE santa_participants SET user_id = ?, claimed_at = ? WHERE id = ?",
                (owner_id, now, ids[organizer_index]),
            )
        for giver, receiver in set(exclusions):
            conn.execute(
                "INSERT INTO santa_exclusions (group_id, giver_id, receiver_id) VALUES (?, ?, ?)",
                (group_id, ids[giver], ids[receiver]),
            )
    found = group_for_owner(group_id, owner_id)
    assert found is not None
    return found


_GROUP_COUNTS = """
(SELECT COUNT(*) FROM santa_participants AS p
 WHERE p.group_id = santa_groups.id AND p.claimed_at IS NOT NULL) AS joined_count,
(SELECT COUNT(*) FROM santa_participants AS p WHERE p.group_id = santa_groups.id) AS total_count
"""


def groups_for_owner(owner_id: str) -> list[tuple[SantaGroup, int, int]]:
    """Each live group with how many people claimed a name and how many there are."""
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT {_GROUP_COUNTS}, {_GROUP}
            WHERE events.owner_id = ? AND events.delete_after > ?
            ORDER BY events.created_at DESC
            """,
            (owner_id, utc_now()),
        ).fetchall()
    return [(row_to_group(row), int(row["joined_count"]), int(row["total_count"])) for row in rows]


def groups_with_counts(group_ids: Sequence[str]) -> dict[str, tuple[SantaGroup, int, int]]:
    """Live groups by id, each with how many people claimed a name and how many there are."""
    if not group_ids:
        return {}
    marks = ", ".join("?" for _ in group_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {_GROUP_COUNTS}, {_GROUP} WHERE santa_groups.id IN ({marks}) AND events.delete_after > ?",
            (*group_ids, utc_now()),
        ).fetchall()
    return {row["id"]: (row_to_group(row), int(row["joined_count"]), int(row["total_count"])) for row in rows}


def group_for_owner(group_id: str, owner_id: str) -> SantaGroup | None:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {_GROUP} WHERE santa_groups.id = ? AND events.owner_id = ? AND events.delete_after > ?",
            (group_id, owner_id, utc_now()),
        ).fetchone()
    return row_to_group(row) if row else None


def group_by_slug(slug: str) -> SantaGroup | None:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {_GROUP} WHERE santa_groups.slug = ? AND events.delete_after > ?",
            (slug, utc_now()),
        ).fetchone()
    return row_to_group(row) if row else None


def participations(user_id: str) -> list[SantaParticipant]:
    """The people tied to this account in live groups, the ones it organizes included. At most one
    per group (unique index)."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT p.* FROM santa_participants AS p
            JOIN events ON events.id = p.group_id
            WHERE p.user_id = ? AND events.delete_after > ?
            """,
            (user_id, utc_now()),
        ).fetchall()
    return [row_to_participant(row) for row in rows]


def participants(group_id: str) -> list[SantaParticipant]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM santa_participants WHERE group_id = ? ORDER BY created_at, name_key",
            (group_id,),
        ).fetchall()
    return [row_to_participant(row) for row in rows]


def exclusions(group_id: str) -> list[tuple[str, str]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT giver_id, receiver_id FROM santa_exclusions WHERE group_id = ? ORDER BY giver_id, receiver_id",
            (group_id,),
        ).fetchall()
    return [(row["giver_id"], row["receiver_id"]) for row in rows]


def wishlist_flags(group_id: str) -> set[str]:
    """Ids of the people who have at least one wish or a linked Wishly list."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT p.id FROM santa_participants AS p
            WHERE p.group_id = ?
              AND (p.wishlist_list_id IS NOT NULL
                   OR EXISTS (SELECT 1 FROM santa_wishes AS w WHERE w.participant_id = p.id))
            """,
            (group_id,),
        ).fetchall()
    return {row["id"] for row in rows}


# Group fields kept in `events`, by their name in `SantaGroup`.
_EVENT_COLUMNS = {"name": "title", "event_at": "starts_at", "delete_after": "delete_after"}
_GROUP_COLUMNS = {"budget_min_cents", "budget_max_cents", "allow_self_join", "avoid_reciprocal"}


def update_group(group_id: str, changes: Mapping[str, Any]) -> None:
    event = {_EVENT_COLUMNS[key]: value for key, value in changes.items() if key in _EVENT_COLUMNS}
    sets = {key: value for key, value in changes.items() if key in _GROUP_COLUMNS}
    if not sets and not event:
        return
    for key in ("allow_self_join", "avoid_reciprocal"):
        if key in sets:
            sets[key] = 1 if sets[key] else 0
    now = utc_now()
    with connect() as conn:
        events_db.update_event(conn, group_id, event, now)
        assignments = "".join(f"{key} = ?, " for key in sets)
        conn.execute(
            f"UPDATE santa_groups SET {assignments}updated_at = ? WHERE id = ?", (*sets.values(), now, group_id)
        )


def delete_group(group_id: str, owner_id: str) -> bool:
    """The group, its people, wishes, exclusions and pairs go with the event (cascade)."""
    return events_db.delete_event(group_id, owner_id, KIND)


def participant_count(group_id: str) -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM santa_participants WHERE group_id = ?", (group_id,)).fetchone()
    return int(row["n"])


def name_taken(group_id: str, name: str, *, except_id: str | None = None) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM santa_participants WHERE group_id = ? AND name_key = ?",
            (group_id, name_key(name)),
        ).fetchone()
    return row is not None and row["id"] != except_id


def add_participant(group_id: str, name: str) -> str:
    with connect() as conn:
        return _insert_participant(conn, group_id, name, utc_now())


def get_participant(group_id: str, participant_id: str) -> SantaParticipant | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM santa_participants WHERE id = ? AND group_id = ?",
            (participant_id, group_id),
        ).fetchone()
    return row_to_participant(row) if row else None


def rename_participant(group_id: str, participant_id: str, name: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE santa_participants SET name = ?, name_key = ? WHERE id = ? AND group_id = ?",
            (name, name_key(name), participant_id, group_id),
        )


def remove_participant(group_id: str, participant_id: str) -> None:
    """Their exclusions, wishes and draw pairs go with them (foreign keys with cascade)."""
    with connect() as conn:
        conn.execute("DELETE FROM santa_participants WHERE id = ? AND group_id = ?", (participant_id, group_id))


def replace_exclusions(group_id: str, pairs: Sequence[tuple[str, str]]) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM santa_exclusions WHERE group_id = ?", (group_id,))
        for giver, receiver in sorted(set(pairs)):
            conn.execute(
                "INSERT INTO santa_exclusions (group_id, giver_id, receiver_id) VALUES (?, ?, ?)",
                (group_id, giver, receiver),
            )


def run_draw(group_id: str, expected_version: int, redo: bool) -> DrawResult | None:
    """Draws once for `expected_version`. None means the group moved on (another click won).

    The group row is locked on Postgres, and the version check in the UPDATE makes a second click
    with the same version a no-op on both engines. Only the new draw's pairs are kept.
    """
    now = utc_now()
    status = "drawn" if redo else "draft"
    with connect() as conn:
        lock_clause = " FOR UPDATE" if conn._postgres else ""
        row = conn.execute(f"SELECT * FROM santa_groups WHERE id = ?{lock_clause}", (group_id,)).fetchone()
        if row is None or int(row["draw_version"]) != expected_version or row["status"] != status:
            return None
        people = [
            item["id"]
            for item in conn.execute(
                "SELECT id FROM santa_participants WHERE group_id = ? ORDER BY created_at, name_key", (group_id,)
            ).fetchall()
        ]
        forbidden = [
            (item["giver_id"], item["receiver_id"])
            for item in conn.execute(
                "SELECT giver_id, receiver_id FROM santa_exclusions WHERE group_id = ?", (group_id,)
            ).fetchall()
        ]
        result = draw(people, forbidden, bool(row["avoid_reciprocal"]))
        if isinstance(result, DrawError):
            return result
        version = expected_version + 1
        cursor = conn.execute(
            """
            UPDATE santa_groups
            SET status = 'drawn', draw_version = ?, relaxed = ?, drawn_at = ?, updated_at = ?
            WHERE id = ? AND draw_version = ? AND status = ?
            """,
            (version, 1 if result.relaxed else 0, now, now, group_id, expected_version, status),
        )
        if cursor.rowcount == 0:
            return None
        conn.execute("DELETE FROM santa_assignments WHERE group_id = ?", (group_id,))
        for giver, receiver in result.pairs:
            conn.execute(
                "INSERT INTO santa_assignments (group_id, draw_version, giver_id, receiver_id) VALUES (?, ?, ?, ?)",
                (group_id, version, giver, receiver),
            )
    return result


def reopen(group_id: str) -> bool:
    now = utc_now()
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE santa_groups SET status = 'draft', relaxed = 0, drawn_at = NULL, updated_at = ?
            WHERE id = ? AND status = 'drawn'
            """,
            (now, group_id),
        )
        if cursor.rowcount == 0:
            return False
        conn.execute("DELETE FROM santa_assignments WHERE group_id = ?", (group_id,))
    return True


def receiver_of(group_id: str, version: int, giver_id: str) -> str | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT receiver_id FROM santa_assignments WHERE group_id = ? AND draw_version = ? AND giver_id = ?",
            (group_id, version, giver_id),
        ).fetchone()
    return row["receiver_id"] if row else None


def claim(group_id: str, participant_id: str, token_hash: str) -> bool:
    """Only the first person to pick a name gets it: the UPDATE runs only while it is unclaimed."""
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE santa_participants SET claimed_at = ?, token_hash = ?
            WHERE id = ? AND group_id = ? AND claimed_at IS NULL
            """,
            (utc_now(), token_hash, participant_id, group_id),
        )
        return cursor.rowcount > 0


def join(group_id: str, name: str, token_hash: str) -> str:
    now = utc_now()
    participant_id = str(uuid4())
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO santa_participants (id, group_id, name, name_key, claimed_at, token_hash, viewed_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (participant_id, group_id, name, name_key(name), now, token_hash, now),
        )
    return participant_id


def participant_by_token(group_id: str, token_hash: str) -> SantaParticipant | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM santa_participants WHERE token_hash = ? AND group_id = ?",
            (token_hash, group_id),
        ).fetchone()
    return row_to_participant(row) if row else None


def mark_viewed(participant_id: str, version: int) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE santa_participants
            SET viewed_version = ?, first_viewed_at = COALESCE(first_viewed_at, ?)
            WHERE id = ?
            """,
            (version, utc_now(), participant_id),
        )


def release(group_id: str, participant_id: str) -> None:
    """Frees a name for someone else: the token, account, e-mail and linked list go; the wishes stay."""
    with connect() as conn:
        conn.execute(
            """
            UPDATE santa_participants
            SET claimed_at = NULL, token_hash = NULL, user_id = NULL, email = NULL, email_consent_at = NULL,
                wishlist_list_id = NULL, first_viewed_at = NULL, viewed_version = 0
            WHERE id = ? AND group_id = ?
            """,
            (participant_id, group_id),
        )


def row_to_wish(row: Row) -> SantaWish:
    return {
        "id": row["id"],
        "participant_id": row["participant_id"],
        "title": row["title"],
        "url": row["url"],
        "price_cents": row["price_cents"],
        "position": int(row["position"] or 0),
        "created_at": row["created_at"],
    }


def wishes(participant_id: str) -> list[SantaWish]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM santa_wishes WHERE participant_id = ? ORDER BY position, created_at",
            (participant_id,),
        ).fetchall()
    return [row_to_wish(row) for row in rows]


def add_wish(participant_id: str, title: str, url: str | None, price_cents: int | None) -> str:
    wish_id = str(uuid4())
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM santa_wishes WHERE participant_id = ?",
            (participant_id,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO santa_wishes (id, participant_id, title, url, price_cents, position, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (wish_id, participant_id, title, url, price_cents, int(row["next_pos"]), utc_now()),
        )
    return wish_id


def get_wish(participant_id: str, wish_id: str) -> SantaWish | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM santa_wishes WHERE id = ? AND participant_id = ?", (wish_id, participant_id)
        ).fetchone()
    return row_to_wish(row) if row else None


def update_wish(wish_id: str, title: str, url: str | None, price_cents: int | None) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE santa_wishes SET title = ?, url = ?, price_cents = ? WHERE id = ?",
            (title, url, price_cents, wish_id),
        )


def delete_wish(wish_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM santa_wishes WHERE id = ?", (wish_id,))


def set_linked_list(participant_id: str, list_id: str | None) -> None:
    with connect() as conn:
        conn.execute("UPDATE santa_participants SET wishlist_list_id = ? WHERE id = ?", (list_id, participant_id))


def linked_list(list_id: str) -> tuple[str, list[Item]] | None:
    """Name and items still to buy of a linked Wishly list, in the list's manual order."""
    with connect() as conn:
        row = conn.execute("SELECT name FROM lists WHERE id = ?", (list_id,)).fetchone()
    if row is None:
        return None
    items = [item for item in list_items(list_id) if not item["purchased"]]
    items.sort(key=lambda item: (item["position"], item["created_at"]))
    return row["name"], items


def item_on_linked_list(group_id: str, item_id: str) -> Item | None:
    """The item, when it is on a list that someone in this group linked."""
    with connect() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM items
            JOIN santa_participants AS p ON p.wishlist_list_id = items.list_id
            WHERE items.id = ? AND p.group_id = ?
            """,
            (item_id, group_id),
        ).fetchone()
    return get_item(item_id) if row else None


def set_email(participant_id: str, email: str | None) -> None:
    """Saves the address with the moment consent was given, or removes both."""
    with connect() as conn:
        conn.execute(
            "UPDATE santa_participants SET email = ?, email_consent_at = ? WHERE id = ?",
            (email, utc_now() if email else None, participant_id),
        )


def delete_expired_groups(now: str, *, batch: int = 500) -> int:
    """Deletes groups past `delete_after`; participants, wishes, exclusions and pairs cascade."""
    return events_db.delete_expired(now, KIND, batch=batch)


def _untie(conn: Any, group_id: str, user_id: str) -> None:
    """Unties the account. A person who never claimed by link becomes a free name again."""
    conn.execute(
        """
        UPDATE santa_participants
        SET claimed_at = NULL, first_viewed_at = NULL, viewed_version = 0, wishlist_list_id = NULL
        WHERE group_id = ? AND user_id = ? AND token_hash IS NULL
        """,
        (group_id, user_id),
    )
    conn.execute("UPDATE santa_participants SET user_id = NULL WHERE group_id = ? AND user_id = ?", (group_id, user_id))


def set_account_participant(group_id: str, user_id: str, participant_id: str | None) -> bool:
    """Ties the account to `participant_id` (or unties it with None). False when that person already
    joined by link or belongs to someone else. One person per account in each group, so a new choice
    moves the tie."""
    now = utc_now()
    with connect() as conn:
        if participant_id is None:
            _untie(conn, group_id, user_id)
            return True
        current = conn.execute(
            "SELECT id FROM santa_participants WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        ).fetchone()
        if current is not None and current["id"] == participant_id:
            return True
        target = conn.execute(
            "SELECT claimed_at, token_hash, user_id FROM santa_participants WHERE id = ? AND group_id = ?",
            (participant_id, group_id),
        ).fetchone()
        if target is None or target["token_hash"] is not None or target["claimed_at"] is not None:
            return False
        _untie(conn, group_id, user_id)
        cursor = conn.execute(
            """
            UPDATE santa_participants SET user_id = ?, claimed_at = ?
            WHERE id = ? AND group_id = ? AND claimed_at IS NULL AND token_hash IS NULL
            """,
            (user_id, now, participant_id, group_id),
        )
        return cursor.rowcount > 0


# No other person of the group is tied to this account. Kept in the same statement as the write,
# so the unique index on (group_id, user_id) is the last line of defence, not the usual one.
_NO_OTHER_TIE = """
NOT EXISTS (SELECT 1 FROM santa_participants AS other WHERE other.group_id = ? AND other.user_id = ?)
"""


def claim_for_account(group_id: str, participant_id: str, user_id: str) -> bool:
    """Like `claim`, but the name goes to the account and there is no token."""
    with connect() as conn:
        cursor = conn.execute(
            f"""
            UPDATE santa_participants SET claimed_at = ?, user_id = ?
            WHERE id = ? AND group_id = ? AND claimed_at IS NULL AND {_NO_OTHER_TIE}
            """,
            (utc_now(), user_id, participant_id, group_id, group_id, user_id),
        )
        return cursor.rowcount > 0


def join_for_account(group_id: str, name: str, user_id: str) -> str:
    now = utc_now()
    participant_id = str(uuid4())
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO santa_participants (id, group_id, name, name_key, claimed_at, user_id, viewed_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (participant_id, group_id, name, name_key(name), now, user_id, now),
        )
    return participant_id


def tie_token_to_account(group_id: str, participant_id: str, token_hash: str, user_id: str) -> bool:
    """Trades the personal token for the account. False when the token changed meanwhile or the
    account already has another person in the group."""
    with connect() as conn:
        cursor = conn.execute(
            f"""
            UPDATE santa_participants SET user_id = ?, token_hash = NULL
            WHERE id = ? AND group_id = ? AND token_hash = ? AND user_id IS NULL AND {_NO_OTHER_TIE}
            """,
            (user_id, participant_id, group_id, token_hash, group_id, user_id),
        )
        return cursor.rowcount > 0


def untie_to_token(participant_id: str, user_id: str, token_hash: str) -> bool:
    """The account lets go of the person, who keeps their part through a new personal token. The
    linked Wishly list belongs to the account, so it goes too."""
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE santa_participants SET user_id = NULL, token_hash = ?, wishlist_list_id = NULL
            WHERE id = ? AND user_id = ?
            """,
            (token_hash, participant_id, user_id),
        )
        return cursor.rowcount > 0


def participant_by_account(group_id: str, user_id: str) -> SantaParticipant | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM santa_participants WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        ).fetchone()
    return row_to_participant(row) if row else None
