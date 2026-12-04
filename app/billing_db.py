"""What Stripe changed on an account: the customer, the subscription, and the events already applied."""

from __future__ import annotations

from datetime import datetime

from app.db import _USER_SQL, connect, get_user, row_to_user, utc_now
from app.rows import User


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


def save_subscription(
    user_id: str, subscription_id: str | None, status: str | None, plus_until: datetime | None
) -> User | None:
    """Stores what the subscription grants now. When Plus stops, `plus_ended_at` records the moment."""
    now = utc_now()
    until = plus_until.isoformat() if plus_until is not None else None
    with connect() as conn:
        row = conn.execute("SELECT plus_until FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            return None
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


def claim_event(event_id: str, kind: str) -> bool:
    """True the first time an event id is seen. The insert rolls back with the request if handling fails."""
    with connect() as conn:
        cursor = conn.execute(
            "INSERT INTO billing_events (id, type, created_at) VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
            (event_id, kind, utc_now()),
        )
        return cursor.rowcount > 0
