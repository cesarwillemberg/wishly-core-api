"""Outbound clicks (migration 020): which stores the product links lead to, and nothing about who."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TypedDict
from uuid import uuid4

from app.db import connect, utc_now


class ClickCount(TypedDict):
    domain: str
    source: str
    affiliate: bool
    clicks: int


def record_click(domain: str, source: str, affiliate: bool) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO outbound_clicks (id, domain, source, affiliate, created_at) VALUES (?, ?, ?, ?, ?)",
            (str(uuid4()), domain, source, 1 if affiliate else 0, utc_now()),
        )


def click_report(days: int) -> list[ClickCount]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT domain, source, affiliate, COUNT(*) AS clicks FROM outbound_clicks
            WHERE created_at >= ?
            GROUP BY domain, source, affiliate
            ORDER BY COUNT(*) DESC, domain
            """,
            (since,),
        ).fetchall()
    return [
        {
            "domain": row["domain"],
            "source": row["source"],
            "affiliate": bool(row["affiliate"]),
            "clicks": int(row["clicks"]),
        }
        for row in rows
    ]
