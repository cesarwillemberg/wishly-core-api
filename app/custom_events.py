"""The custom event kinds in "Meus eventos" (`app/events.py`): one `EventKindSpec` per kind.

The organizer sees whether the page is a draft, published or closed, and how many are coming (or how
much a goal has raised). A guest sees their own answer and the slug that opens the page.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from app import custom_events_db
from app.event_kinds import KINDS, KindDef
from app.events import Describe, EventDetails, EventKindSpec
from app.rows import CustomKind, EventPage, EventRole, EventRow, User

ANSWER_LABELS = {"going": "Você vai", "maybe": "Você talvez vá", "not_going": "Você não vai"}


def money(cents: int) -> str:
    whole, part = divmod(cents, 100)
    return f"R$ {whole:,}".replace(",", ".") + f",{part:02d}"


def going_label(count: int) -> str:
    return "1 confirmado" if count == 1 else f"{count} confirmados"


def page_state(page: EventPage) -> tuple[str, str]:
    if page["status"] == "draft":
        return "draft", "Rascunho: publique para compartilhar"
    if page["closed_at"]:
        return "closed", "Encerrado"
    return "published", "Publicado"


def progress(kind: KindDef, page: EventPage) -> str | None:
    goal = page["details"].get("goal_cents") if kind.has_goal else None
    if not isinstance(goal, int):
        return None
    raised = page["details"].get("raised_cents")
    return f"{money(raised if isinstance(raised, int) else 0)} de {money(goal)}"


def _participations(kind: CustomKind) -> Callable[[str], list[str]]:
    return lambda user_id: custom_events_db.participations(kind, user_id)


def _describe(kind: KindDef) -> Describe:
    def describe(events: Sequence[EventRow], roles: Mapping[str, EventRole], user: User) -> dict[str, EventDetails]:
        ids = [event["id"] for event in events]
        pages = custom_events_db.pages_by_ids(ids)
        counts = custom_events_db.answer_counts(ids)
        mine = custom_events_db.guests_of_account(user["id"], ids)
        found: dict[str, EventDetails] = {}
        for event in events:
            page = pages.get(event["id"])
            if page is None:
                continue
            status, label = page_state(page)
            if roles.get(event["id"]) == "organizer":
                detail = None
                if status != "draft":
                    detail = progress(kind, page) or going_label(counts.get(page["id"], {}).get("going", 0))
                found[event["id"]] = EventDetails(status=status, status_label=label, detail=detail)
                continue
            guest = mine.get(event["id"])
            if guest is None or page["status"] != "published":
                continue
            found[event["id"]] = EventDetails(
                status=status,
                status_label=ANSWER_LABELS[guest["answer"]],
                detail="Encerrado" if page["closed_at"] else None,
                public_id=page["slug"],
            )
        return found

    return describe


SPECS: dict[CustomKind, EventKindSpec] = {
    kind.kind: EventKindSpec(label=kind.label, participations=_participations(kind.kind), describe=_describe(kind))
    for kind in KINDS.values()
}
