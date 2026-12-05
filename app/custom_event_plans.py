"""Who may publish and edit a custom event.

Publishing needs Wishly Plus or the event's own pass (`event_passes.kind = 'event'`), for every
account: legacy accounts and the time before `WISHLY_PLANS_START` included, because custom events are
new. A draft is always editable. Once Plus ends, an event published with it is read-only until a
pass frees it; deleting it, closing it and removing messages stay open.
"""

from __future__ import annotations

from app import custom_event_rules as rules
from app import custom_events_db, plan_db, plans
from app.db import utc_now
from app.rows import EventPage, User

PUBLISH_MESSAGE = "Para publicar, assine o Wishly Plus ou libere só este evento com o passe de evento."
READ_ONLY_MESSAGE = (
    "Este evento está só para leitura porque o Wishly Plus terminou. Assine de novo ou libere este evento com o passe."
)


def can_publish(user: User, event_id: str) -> bool:
    return plans.is_plus(user) or plan_db.has_pass("event", event_id)


def writable(user: User, page: EventPage) -> bool:
    return page["status"] == "draft" or can_publish(user, page["id"])


def delete_after_for(page: EventPage, starts_at: str | None) -> str:
    """When `page` goes, with `starts_at` as its date, in its current state."""
    return rules.delete_after(
        published=page["status"] == "published",
        starts_at=starts_at,
        created_at=page["created_at"],
        published_at=page["published_at"],
    )


def publish(page: EventPage) -> str:
    """Publishes the draft and returns the new `delete_after` (the one a pass lasts until)."""
    if page["status"] == "published":
        return page["delete_after"]
    until = rules.delete_after(
        published=True, starts_at=page["starts_at"], created_at=page["created_at"], published_at=utc_now()
    )
    custom_events_db.publish(page["id"], until)
    return until
