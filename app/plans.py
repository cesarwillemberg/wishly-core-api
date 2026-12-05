"""Wishly plans: what the free plan allows, who has Plus, and which lists stay editable.

Pure rules over a `User` row and the clock. The counts come from `app.plan_db`.

Nothing here limits anyone until `WISHLY_PLANS_START` (an ISO date-time) is set and reached.
Accounts created before that moment are "legacy": they keep everything they already have and only
stop creating past the limits. Nothing of theirs ever becomes read-only.
"""

from __future__ import annotations

import calendar
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.rows import User
from app.santa_rules import MAX_PARTICIPANTS

logger = logging.getLogger("wishly.plans")

PlanName = Literal["free", "plus"]
LimitKind = Literal["own_lists", "shared_lists", "memberships", "santa_groups", "santa_people"]

FREE_OWN_LISTS = 2
FREE_SHARED_LISTS = 1
FREE_MEMBERSHIPS = 1
FREE_SANTA_GROUPS = 1
FREE_SANTA_PEOPLE = 8
# Days of Plus kept after the end of a paid period, while a renewal (often a Pix) is still arriving.
PLUS_GRACE_DAYS = 3

READ_ONLY_MESSAGE = "Esta lista está só para leitura no plano grátis. Conheça o Wishly Plus."


@dataclass(frozen=True)
class Limits:
    """`None` is unlimited. Secret Santa groups always stop at `MAX_PARTICIPANTS` people."""

    own_lists: int | None
    shared_lists: int | None
    memberships: int | None
    santa_groups: int | None
    santa_people: int


FREE = Limits(
    own_lists=FREE_OWN_LISTS,
    shared_lists=FREE_SHARED_LISTS,
    memberships=FREE_MEMBERSHIPS,
    santa_groups=FREE_SANTA_GROUPS,
    santa_people=FREE_SANTA_PEOPLE,
)
UNLIMITED = Limits(
    own_lists=None, shared_lists=None, memberships=None, santa_groups=None, santa_people=MAX_PARTICIPANTS
)

LIMIT_MESSAGES: dict[LimitKind, str] = {
    "own_lists": f"No plano grátis você pode ter até {FREE_OWN_LISTS} listas. Conheça o Wishly Plus.",
    "shared_lists": (
        f"No plano grátis você pode compartilhar {FREE_SHARED_LISTS} lista. "
        "Pare de compartilhar a outra ou conheça o Wishly Plus."
    ),
    "memberships": (
        f"No plano grátis você pode participar de {FREE_MEMBERSHIPS} lista de outra pessoa. "
        "Saia da outra ou conheça o Wishly Plus."
    ),
    "santa_groups": (
        f"No plano grátis você pode organizar {FREE_SANTA_GROUPS} amigo secreto por vez. Conheça o Wishly Plus."
    ),
    "santa_people": (
        f"No plano grátis cada amigo secreto pode ter até {FREE_SANTA_PEOPLE} pessoas. Conheça o Wishly Plus."
    ),
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_moment(value: str | None) -> datetime | None:
    """An ISO date-time as an aware UTC datetime; a date or a naive value counts as UTC."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def plans_start() -> datetime | None:
    raw = (os.environ.get("WISHLY_PLANS_START") or "").strip()
    if not raw:
        return None
    start = parse_moment(raw)
    if start is None:
        logger.warning("WISHLY_PLANS_START is not an ISO date-time; plans stay off")
    return start


def enforced(now: datetime | None = None) -> bool:
    start = plans_start()
    return start is not None and (now or now_utc()) >= start


def is_legacy(user: User) -> bool:
    start = plans_start()
    created = parse_moment(user["created_at"])
    return start is not None and created is not None and created < start


def is_plus(user: User, now: datetime | None = None) -> bool:
    until = parse_moment(user["plus_until"])
    return until is not None and until > (now or now_utc())


def plan_of(user: User, now: datetime | None = None) -> PlanName:
    return "plus" if is_plus(user, now) else "free"


def limits_for(user: User, now: datetime | None = None) -> Limits:
    if not enforced(now) or is_plus(user, now):
        return UNLIMITED
    return FREE


def restricted(user: User, now: datetime | None = None) -> bool:
    """Whether lists past the free limits are read-only for this account (Plus ran out)."""
    return enforced(now) and not is_legacy(user) and not is_plus(user, now)


ACTIVE_STATUSES = frozenset({"active", "trialing"})
# A renewal that failed keeps Plus this long from the start of the unpaid period, while Stripe
# retries. A Pix Automático renewal alone can take up to 7 days to settle.
PAST_DUE_GRACE_DAYS = 7


def plus_until_for(status: str | None, period_start: datetime | None, period_end: datetime | None) -> datetime | None:
    """Until when a Stripe subscription in `status` grants Plus, or None when it grants nothing."""
    if status in ACTIVE_STATUSES and period_end is not None:
        return period_end + timedelta(days=PLUS_GRACE_DAYS)
    if status == "past_due" and period_start is not None:
        grace = period_start + timedelta(days=PAST_DUE_GRACE_DAYS)
        return min(grace, period_end + timedelta(days=PLUS_GRACE_DAYS)) if period_end is not None else grace
    return None


# Wishly Plus paid once by Pix: this many months, outside any Stripe subscription. While Plus comes only
# from Pix the account's `plus_status` is `PIX_YEAR_STATUS`, which is not a live subscription.
PIX_YEAR_MONTHS = 12
PIX_YEAR_STATUS = "pix_year"


def add_months(moment: datetime, months: int) -> datetime:
    """The same day and time `months` later, or that month's last day (2028-02-29 + 12 is 2029-02-28)."""
    total = moment.month - 1 + months
    year, month = moment.year + total // 12, total % 12 + 1
    return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))


def within(limit: int | None, used: int) -> bool:
    """Whether one more fits under `limit`, given `used` already taken."""
    return limit is None or used < limit


def keep_editable(ordered_ids: Sequence[str], chosen: Sequence[str], limit: int) -> list[str]:
    """Which of `ordered_ids` (oldest first) stay editable: the chosen ones first, then the oldest."""
    available = set(ordered_ids)
    kept: list[str] = []
    for list_id in chosen:
        if list_id in available and list_id not in kept and len(kept) < limit:
            kept.append(list_id)
    for list_id in ordered_ids:
        if len(kept) >= limit:
            break
        if list_id not in kept:
            kept.append(list_id)
    return kept
