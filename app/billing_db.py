"""What Stripe changed on an account: the customer, the subscription, and the events already applied."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from app import plans
from app.db import _USER_SQL, Connection, connect, get_user, row_to_user, utc_now
from app.rows import PixReminder, User

# A Pix year does not take over the status of a subscription that still grants Plus.
_SUBSCRIPTION_KEEPS = frozenset({*plans.ACTIVE_STATUSES, "past_due"})


def set_customer(user_id: str, customer: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET stripe_customer_id = ? WHERE id = ? AND stripe_customer_id IS NULL",
            (customer, user_id),
        )


def user_by_customer(customer: str) -> User | None:
    with connect() as conn:
        row = conn.execute(_USER_SQL + " WHERE users.stripe_customer_id = ?", (customer,)).fetchone()
    return row_to_user(row) if row else None


def _pix_end(conn: Connection, user_id: str) -> datetime | None:
    row = conn.execute(
        "SELECT MAX(expires_at) AS expires_at FROM plus_pix_years WHERE user_id = ?", (user_id,)
    ).fetchone()
    return plans.parse_moment(row["expires_at"]) if row else None


def pix_end(user_id: str) -> datetime | None:
    """The latest end of the account's Pix years, past or future; None without any."""
    with connect() as conn:
        return _pix_end(conn, user_id)


def add_pix_year(user_id: str, session_id: str, months: int) -> bool:
    """Records one paid Pix session as `months` of Plus from the later of now and the current Pix end.
    True only the first time the session is seen; a repeated event or sync adds nothing.
    """
    now = datetime.now(timezone.utc)
    with connect() as conn:
        lock_clause = " FOR UPDATE" if conn._postgres else ""
        user = conn.execute(
            f"SELECT plus_until, plus_status FROM users WHERE id = ?{lock_clause}", (user_id,)
        ).fetchone()
        if user is None:
            return False
        current = _pix_end(conn, user_id)
        base = max(now, current) if current is not None else now
        expires = plans.add_months(base, months)
        cursor = conn.execute(
            """
            INSERT INTO plus_pix_years (id, user_id, stripe_session_id, starts_at, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(stripe_session_id) DO NOTHING
            """,
            (str(uuid4()), user_id, session_id, base.isoformat(), expires.isoformat(), now.isoformat()),
        )
        if cursor.rowcount <= 0:
            return False
        stored = plans.parse_moment(user["plus_until"])
        until = max(stored, expires) if stored is not None else expires
        status = user["plus_status"] if user["plus_status"] in _SUBSCRIPTION_KEEPS else plans.PIX_YEAR_STATUS
        conn.execute(
            "UPDATE users SET plus_until = ?, plus_status = ? WHERE id = ?",
            (until.isoformat(), status, user_id),
        )
    return True


def save_subscription(
    user_id: str, subscription_id: str | None, status: str | None, plus_until: datetime | None
) -> User | None:
    """Stores what the subscription grants now, never ending a paid Pix year earlier.
    When Plus stops, `plus_ended_at` records the moment.
    """
    moment = datetime.now(timezone.utc)
    now = moment.isoformat()
    with connect() as conn:
        row = conn.execute("SELECT plus_until FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            return None
        pix = _pix_end(conn, user_id)
        granted = plus_until is not None and plus_until > moment
        future = [value for value in (plus_until, pix) if value is not None and value > moment]
        effective = max(future) if future else plus_until
        if not granted and pix is not None and pix > moment:
            status = plans.PIX_YEAR_STATUS
        until = effective.isoformat() if effective is not None else None
        previous = row["plus_until"]
        was_plus = bool(previous) and previous > now
        ended = now if was_plus and (until is None or until <= now) else None
        conn.execute(
            """
            UPDATE users
            SET stripe_subscription_id = ?, plus_status = ?, plus_until = ?,
                plus_ended_at = COALESCE(?, plus_ended_at)
            WHERE id = ?
            """,
            (subscription_id, status, until, ended, user_id),
        )
    return get_user(user_id)


def pix_years_to_remind(now: str, until: str, limit: int) -> list[PixReminder]:
    """Pix years ending in `(now, until]` that were not reminded yet, only the account's latest one,
    and only while the account still holds Plus from Pix alone (`plus_status = 'pix_year'`)."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.user_id, users.email, users.display_name, users.full_name, p.expires_at
            FROM plus_pix_years p
            JOIN users ON users.id = p.user_id
            WHERE p.reminded_at IS NULL
              AND p.expires_at > ?
              AND p.expires_at <= ?
              AND users.plus_status = ?
              AND p.expires_at = (SELECT MAX(o.expires_at) FROM plus_pix_years o WHERE o.user_id = p.user_id)
            ORDER BY p.expires_at, p.id
            LIMIT ?
            """,
            (now, until, plans.PIX_YEAR_STATUS, max(1, limit)),
        ).fetchall()
    return [
        PixReminder(
            id=row["id"],
            user_id=row["user_id"],
            email=row["email"],
            display_name=row["display_name"],
            full_name=row["full_name"],
            expires_at=row["expires_at"],
        )
        for row in rows
    ]


def mark_pix_reminded(row_id: str, now: str) -> bool:
    """Marks the reminder sent; False when another run marked it first."""
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE plus_pix_years SET reminded_at = ? WHERE id = ? AND reminded_at IS NULL", (now, row_id)
        )
        return cursor.rowcount > 0


def claim_event(event_id: str, kind: str) -> bool:
    """True the first time an event id is seen. The insert rolls back with the request if handling fails."""
    with connect() as conn:
        cursor = conn.execute(
            "INSERT INTO billing_events (id, type, created_at) VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
            (event_id, kind, utc_now()),
        )
        return cursor.rowcount > 0
