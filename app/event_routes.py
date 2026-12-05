"""`GET /api/me/events`: "Meus eventos", every kind of event of the signed-in account.

Like `secret_santa_routes.py`, this module publishes its models (`response_model=`) and never
imports `main.py`.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth import current_user
from app.events import events_for_user
from app.rows import EventKind, User

router = APIRouter()


class EventSummary(BaseModel):
    id: str
    kind: EventKind
    # "Amigo secreto", "Chá de bebê"... For "outro", `custom_label` names it instead.
    kind_label: str
    category: str | None
    custom_label: str | None
    title: str
    starts_at: str | None
    created_at: str
    role: Literal["organizer", "participant"]
    # The kind's own state (secret Santa: `draft` or `drawn`); `status_label` says it in pt-BR.
    status: str
    status_label: str
    detail: str | None
    # Something waits for this person, such as a draw they have not seen.
    attention: bool
    # What a participant opens the event with (secret Santa: the group slug). Null for organizers.
    public_id: str | None


class EventListResponse(BaseModel):
    events: list[EventSummary]


@router.get("/api/me/events", response_model=EventListResponse)
def my_events(user: User = Depends(current_user)) -> dict[str, Any]:
    """Live events the account organizes or takes part in: upcoming first, then those without a
    date, then those that already happened. Events past their retention date never show."""
    return {"events": events_for_user(user)}
