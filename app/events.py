"""Events of every kind for one account: the ones it organizes and the ones it takes part in.

`EVENT_KINDS` is the registry. A kind says where an account takes part (its own table, so there is
never a second copy of who is in what) and how to describe each event: a status in plain words
for the card, written here in pt-BR like the bell texts, so the clients only show it.

A new kind adds a value to `EventKind` in `app/rows.py` and an entry here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from app import events_db
from app.rows import EventKind, EventRole, EventRow, User


@dataclass(frozen=True)
class EventDetails:
    # The kind's own state, for the client to tell states apart (secret Santa: draft or drawn).
    status: str
    status_label: str
    detail: str | None = None
    # Something waits for this person (a draw they have not seen yet).
    attention: bool = False
    # What a participant opens the event with (secret Santa: the group slug). Never for organizers.
    public_id: str | None = None


Describe = Callable[[Sequence[EventRow], Mapping[str, EventRole], User], dict[str, EventDetails]]


@dataclass(frozen=True)
class EventKindSpec:
    label: str
    # Ids of the live events of this kind where the account takes part.
    participations: Callable[[str], list[str]]
    # Details by event id. An event left out is not shown (it went away meanwhile).
    describe: Describe


def _registry() -> dict[EventKind, EventKindSpec]:
    from app import custom_events, santa_events

    registry: dict[EventKind, EventKindSpec] = {"secret_santa": santa_events.SPEC}
    for kind, spec in custom_events.SPECS.items():
        registry[kind] = spec
    return registry


EVENT_KINDS: dict[EventKind, EventKindSpec] = _registry()


def _moment(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _order(event: EventRow, now: datetime) -> tuple[int, float]:
    """Upcoming first (soonest first), then without a date (newest first), then past (latest first)."""
    starts = _moment(event["starts_at"])
    if starts is not None and starts >= now:
        return (0, starts.timestamp())
    if starts is None:
        created = _moment(event["created_at"])
        return (1, -(created.timestamp() if created else 0.0))
    return (2, -starts.timestamp())


def events_for_user(user: User) -> list[dict[str, object]]:
    roles: dict[str, EventRole] = {}
    rows: dict[str, EventRow] = {}
    for event in events_db.owned_live(user["id"]):
        roles[event["id"]] = "organizer"
        rows[event["id"]] = event
    joined = [
        event_id
        for spec in EVENT_KINDS.values()
        for event_id in spec.participations(user["id"])
        if event_id not in roles
    ]
    for event in events_db.live_by_ids(joined):
        roles[event["id"]] = "participant"
        rows[event["id"]] = event

    answer: list[dict[str, object]] = []
    for kind, spec in EVENT_KINDS.items():
        of_kind = [event for event in rows.values() if event["kind"] == kind]
        if not of_kind:
            continue
        details = spec.describe(of_kind, roles, user)
        for event in of_kind:
            found = details.get(event["id"])
            if found is None:
                continue
            answer.append(
                {
                    "id": event["id"],
                    "kind": kind,
                    "kind_label": spec.label,
                    "category": event["category"],
                    "custom_label": event["custom_label"],
                    "title": event["title"],
                    "starts_at": event["starts_at"],
                    "created_at": event["created_at"],
                    "role": roles[event["id"]],
                    "status": found.status,
                    "status_label": found.status_label,
                    "detail": found.detail,
                    "attention": found.attention,
                    "public_id": found.public_id if roles[event["id"]] == "participant" else None,
                }
            )
    now = datetime.now(timezone.utc)
    answer.sort(key=lambda item: _order(rows[str(item["id"])], now))
    return answer
