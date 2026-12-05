"""Secret Santa as an event kind (`app/events.py`).

The organizer sees how many people joined; a participant sees only their own state and the slug
that opens their part. Nothing here names pairs, tokens or e-mails.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from app import santa_db
from app.events import EventDetails, EventKindSpec
from app.rows import EventRole, EventRow, User

_WAITING = "Aguardando o sorteio"
_DRAWN = "Sorteio feito"
_TO_SEE = "Sorteio feito: veja quem você tirou"


def _participations(user_id: str) -> list[str]:
    return [person["group_id"] for person in santa_db.participations(user_id)]


def _describe(events: Sequence[EventRow], roles: Mapping[str, EventRole], user: User) -> dict[str, EventDetails]:
    groups = santa_db.groups_with_counts([event["id"] for event in events])
    mine = {person["group_id"]: person for person in santa_db.participations(user["id"])}
    found: dict[str, EventDetails] = {}
    for event in events:
        entry = groups.get(event["id"])
        if entry is None:
            continue
        group, joined, total = entry
        drawn = group["status"] == "drawn"
        if roles.get(event["id"]) == "organizer":
            found[event["id"]] = EventDetails(
                status=group["status"],
                status_label=_DRAWN if drawn else _WAITING,
                detail=None if drawn else f"{joined} de {total} já entraram",
            )
            continue
        person = mine.get(event["id"])
        if person is None:
            continue
        unseen = drawn and person["viewed_version"] != group["draw_version"]
        found[event["id"]] = EventDetails(
            status=group["status"],
            status_label=_TO_SEE if unseen else _DRAWN if drawn else _WAITING,
            detail=f"Você é {person['name']}",
            attention=unseen,
            public_id=group["slug"],
        )
    return found


SPEC = EventKindSpec(label="Amigo secreto", participations=_participations, describe=_describe)
