"""Custom events for their organizer: create, edit, publish, close, link a list, and the daily crons.

Like `secret_santa_routes.py`, this module publishes its models (`response_model=`) and never imports
`main.py`. Another account's event answers the same 404 as a missing one.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict

from app import account_mail, account_rules, custom_events_db, db, event_mail, plan_db, plans
from app import custom_event_rules as rules
from app.account_routes import web_base
from app.auth import current_user
from app.custom_event_plans import PUBLISH_MESSAGE, READ_ONLY_MESSAGE, can_publish, delete_after_for, publish, writable
from app.custom_events import page_state
from app.email_links import event_digest_unsubscribe_url
from app.event_kinds import KINDS, KindDef, kind_of
from app.limit import limit_event_create
from app.plan_routes import require_list_slot
from app.rows import EventPage, User

JsonObject = dict[str, Any]
router = APIRouter()
logger = logging.getLogger("wishly.events")

NOT_FOUND = "Evento não encontrado."
ANSWER_VALUES = Literal["going", "maybe", "not_going"]


# --- Models ---


class KindFields(BaseModel):
    """The fields of every kind. Each kind reads only its own (`app/event_kinds/`); the rest are ignored."""

    model_config = ConfigDict(extra="ignore")

    # Chá de bebê. `baby_sex`: menino, menina or surpresa.
    baby_name: str | None = None
    baby_sex: str | None = None
    # Aniversário.
    person_name: str | None = None
    turning_age: int | None = None
    # Vaquinha (`goal_text` is what the money is for), ajuda and doação. `raised_cents` is marked by hand.
    goal_text: str | None = None
    goal_cents: int | None = None
    raised_cents: int | None = None
    # Ajuda.
    beneficiary: str | None = None
    reason: str | None = None
    # Doação.
    cause: str | None = None
    drop_off: str | None = None


class PixInfo(BaseModel):
    key: str
    key_type: Literal["cpf", "cnpj", "email", "phone", "random"]
    name: str
    city: str


class GuestCounts(BaseModel):
    going: int
    maybe: int
    not_going: int


class OrganizerGuest(BaseModel):
    id: str
    name: str
    answer: ANSWER_VALUES
    message: str | None
    message_at: str | None
    created_at: str
    updated_at: str
    # Answered signed in to a Wishly account.
    has_account: bool


class EventListLink(BaseModel):
    id: str
    name: str
    item_count: int


class OrganizerEvent(BaseModel):
    id: str
    kind: Literal["cha_de_bebe", "aniversario", "vaquinha", "ajuda", "doacao", "outro"]
    kind_label: str
    custom_label: str | None
    title: str
    starts_at: str | None
    location: str | None
    description: str | None
    details: KindFields
    slug: str
    # draft, published or closed (published and no longer taking answers).
    status: Literal["draft", "published", "closed"]
    status_label: str
    published_at: str | None
    closed_at: str | None
    delete_after: str
    created_at: str
    updated_at: str
    list: EventListLink | None
    show_guests: bool
    show_messages: bool
    email_digest: bool
    pix: PixInfo | None
    # False once Plus ended and no pass frees the event: only deleting, closing and removing
    # messages stay open.
    writable: bool
    # Publishing needs no payment (Wishly Plus or a pass).
    can_publish: bool
    pass_until: str | None
    counts: GuestCounts
    guests: list[OrganizerGuest]


class CreateEventBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: str | None = None
    title: str | None = None
    # Only for "outro": what the event is.
    custom_label: str | None = None
    starts_at: str | None = None
    location: str | None = None
    description: str | None = None
    details: KindFields = KindFields()
    pix_key: str | None = None
    pix_name: str | None = None
    pix_city: str | None = None
    show_guests: bool = False
    show_messages: bool = False
    email_digest: bool = True
    # Link one of the account's own lists, or create a new one named after the event.
    list_id: str | None = None
    new_list: bool = False


class UpdateEventBody(BaseModel):
    """Only the fields sent change. `starts_at: null` removes the date; `pix_key: null` removes the Pix."""

    model_config = ConfigDict(extra="ignore")

    title: str | None = None
    custom_label: str | None = None
    starts_at: str | None = None
    location: str | None = None
    description: str | None = None
    details: KindFields | None = None
    pix_key: str | None = None
    pix_name: str | None = None
    pix_city: str | None = None
    show_guests: bool | None = None
    show_messages: bool | None = None
    email_digest: bool | None = None


class LinkEventListBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # One of the account's own lists, or null to unlink.
    list_id: str | None = None


# --- Helpers ---


def owned_page(event_id: str, user: User) -> EventPage:
    found = custom_events_db.page_for_owner(event_id, user["id"])
    if found is None:
        raise HTTPException(404, NOT_FOUND)
    return found


def require_writable(page: EventPage, user: User) -> None:
    if not writable(user, page):
        raise HTTPException(402, READ_ONLY_MESSAGE)


def _fresh_slug() -> str:
    for _ in range(12):
        slug = rules.new_slug()
        if not custom_events_db.slug_taken(slug):
            return slug
    raise HTTPException(500, "Não foi possível criar o link do evento.")


def clean_pix(kind: KindDef, key: str | None, name: str | None, city: str | None) -> dict[str, str | None]:
    cleaned = rules.clean_pix_key(key)
    if cleaned is None:
        if kind.pix_required:
            raise HTTPException(
                400, f"Informe a chave Pix: sem ela ninguém consegue contribuir com {kind.label.lower()}."
            )
        return {"pix_key": None, "pix_name": None, "pix_city": None}
    return {"pix_key": cleaned, "pix_name": rules.clean_pix_name(name), "pix_city": rules.clean_pix_city(city)}


def sent_fields(model: BaseModel) -> dict[str, Any]:
    return {field: getattr(model, field) for field in model.model_fields_set}


def owned_list(list_id: str, user: User) -> str:
    if db.get_owned_list(list_id, user["id"]) is None:
        raise HTTPException(404, "Lista não encontrada.")
    return list_id


def organizer_event(page: EventPage, user: User) -> JsonObject:
    kind = KINDS[page["kind"]]
    status, label = page_state(page)
    people = custom_events_db.guests(page["id"])
    counts = {"going": 0, "maybe": 0, "not_going": 0}
    for guest in people:
        counts[guest["answer"]] += 1
    linked = custom_events_db.list_summary(page["list_id"]) if page["list_id"] else None
    passes = [
        entry
        for entry in plan_db.passes_for(user["id"])
        if entry["kind"] == "event" and entry["target_id"] == page["id"]
    ]
    return {
        "id": page["id"],
        "kind": page["kind"],
        "kind_label": kind.label,
        "custom_label": page["custom_label"],
        "title": page["title"],
        "starts_at": page["starts_at"],
        "location": page["location"],
        "description": page["description"],
        "details": page["details"],
        "slug": page["slug"],
        "status": status,
        "status_label": label,
        "published_at": page["published_at"],
        "closed_at": page["closed_at"],
        "delete_after": page["delete_after"],
        "created_at": page["created_at"],
        "updated_at": page["updated_at"],
        "list": (
            {"id": page["list_id"], "name": linked[0], "item_count": linked[1]} if linked and page["list_id"] else None
        ),
        "show_guests": page["show_guests"],
        "show_messages": page["show_messages"],
        "email_digest": page["email_digest"],
        "pix": pix_info(page),
        "writable": writable(user, page),
        "can_publish": can_publish(user, page["id"]),
        "pass_until": passes[-1]["expires_at"] if passes else None,
        "counts": counts,
        "guests": [
            {
                "id": guest["id"],
                "name": guest["name"],
                "answer": guest["answer"],
                "message": guest["message"],
                "message_at": guest["message_at"],
                "created_at": guest["created_at"],
                "updated_at": guest["updated_at"],
                "has_account": guest["user_id"] is not None,
            }
            for guest in people
        ],
    }


def pix_info(page: EventPage) -> JsonObject | None:
    key = page["pix_key"]
    if not key:
        return None
    return {
        "key": key,
        "key_type": rules.pix_key_type(key),
        "name": page["pix_name"] or "",
        "city": page["pix_city"] or "",
    }


# --- Organizer ---


@router.post("/api/events", status_code=201, response_model=OrganizerEvent)
def create_event(
    body: CreateEventBody, user: User = Depends(current_user), _: None = Depends(limit_event_create)
) -> JsonObject:
    kind = kind_of(body.kind)
    if kind is None:
        raise HTTPException(400, "Escolha o tipo de evento.")
    title = rules.clean_title(body.title)
    label = rules.clean_custom_label(body.custom_label) if kind.needs_label else None
    starts_at = rules.clean_starts_at(body.starts_at)
    details = kind.clean(sent_fields(body.details), {})
    page: dict[str, Any] = {
        "location": rules.clean_line(body.location, rules.MAX_LOCATION, "O local"),
        "description": rules.clean_text(body.description, rules.MAX_DESCRIPTION, "A descrição"),
        "show_guests": body.show_guests,
        "show_messages": body.show_messages,
        "email_digest": body.email_digest,
        **clean_pix(kind, body.pix_key, body.pix_name, body.pix_city),
    }
    if body.list_id and body.new_list:
        raise HTTPException(400, "Escolha vincular uma lista sua ou criar uma nova.")
    if body.list_id:
        page["list_id"] = owned_list(body.list_id, user)
    published = plans.is_plus(user)
    if not published and custom_events_db.draft_count(user["id"]) >= rules.MAX_DRAFTS:
        raise HTTPException(409, f"Você já tem {rules.MAX_DRAFTS} rascunhos de evento. Publique ou apague um deles.")
    if body.new_list:
        require_list_slot(user)
        page["list_id"] = db.create_list(user["id"], title)["id"]
    now = db.utc_now()
    created = custom_events_db.create(
        user["id"],
        kind,
        slug=_fresh_slug(),
        title=title,
        custom_label=label,
        starts_at=starts_at,
        published=published,
        delete_after=rules.delete_after(published=published, starts_at=starts_at, created_at=now, published_at=now),
        page=page,
        details=details,
        now=now,
    )
    return organizer_event(created, user)


@router.get("/api/events/{event_id}", response_model=OrganizerEvent)
def get_event(event_id: str, user: User = Depends(current_user)) -> JsonObject:
    return organizer_event(owned_page(event_id, user), user)


# Fields a read-only event still takes: the summary is about answers, which stay open.
_ALWAYS = frozenset({"email_digest"})


@router.patch("/api/events/{event_id}", response_model=OrganizerEvent)
def update_event(event_id: str, body: UpdateEventBody, user: User = Depends(current_user)) -> JsonObject:
    page = owned_page(event_id, user)
    sent = body.model_fields_set
    if sent - _ALWAYS:
        require_writable(page, user)
    kind = KINDS[page["kind"]]
    event: dict[str, Any] = {}
    columns: dict[str, Any] = {}
    if "title" in sent:
        event["title"] = rules.clean_title(body.title)
    if "custom_label" in sent and kind.needs_label:
        event["custom_label"] = rules.clean_custom_label(body.custom_label)
    if "starts_at" in sent:
        starts_at = rules.clean_starts_at(body.starts_at)
        event["starts_at"] = starts_at
        event["delete_after"] = delete_after_for(page, starts_at)
    if "location" in sent:
        columns["location"] = rules.clean_line(body.location, rules.MAX_LOCATION, "O local")
    if "description" in sent:
        columns["description"] = rules.clean_text(body.description, rules.MAX_DESCRIPTION, "A descrição")
    if sent & {"pix_key", "pix_name", "pix_city"}:
        key = body.pix_key if "pix_key" in sent else page["pix_key"]
        name = body.pix_name if "pix_name" in sent else page["pix_name"]
        city = body.pix_city if "pix_city" in sent else page["pix_city"]
        columns.update(clean_pix(kind, key, name, city))
    for flag in ("show_guests", "show_messages", "email_digest"):
        value = getattr(body, flag)
        if flag in sent and value is not None:
            columns[flag] = value
    details = kind.clean(sent_fields(body.details), page["details"]) if "details" in sent and body.details else None
    custom_events_db.update(page, event=event, columns=columns, details=details)
    if "delete_after" in event and page["status"] == "published":
        custom_events_db.extend_passes(page["id"], event["delete_after"])
    return organizer_event(owned_page(event_id, user), user)


@router.delete("/api/events/{event_id}", status_code=204)
def delete_event(event_id: str, user: User = Depends(current_user)) -> Response:
    page = owned_page(event_id, user)
    custom_events_db.delete(page["id"], user["id"], page["kind"])
    return Response(status_code=204)


@router.post("/api/events/{event_id}/publish", response_model=OrganizerEvent)
def publish_event(event_id: str, user: User = Depends(current_user)) -> JsonObject:
    page = owned_page(event_id, user)
    if page["status"] == "draft":
        if not can_publish(user, page["id"]):
            raise HTTPException(402, PUBLISH_MESSAGE)
        publish(page)
    return organizer_event(owned_page(event_id, user), user)


def _published(page: EventPage) -> None:
    if page["status"] != "published":
        raise HTTPException(409, "Publique o evento antes.")


@router.post("/api/events/{event_id}/close", response_model=OrganizerEvent)
def close_event(event_id: str, user: User = Depends(current_user)) -> JsonObject:
    """Stops new answers and messages. The page stays up, and so do reservations on the list."""
    page = owned_page(event_id, user)
    _published(page)
    if not page["closed_at"]:
        custom_events_db.update(page, event={}, columns={"closed_at": db.utc_now()}, details=None)
    return organizer_event(owned_page(event_id, user), user)


@router.post("/api/events/{event_id}/reopen", response_model=OrganizerEvent)
def reopen_event(event_id: str, user: User = Depends(current_user)) -> JsonObject:
    page = owned_page(event_id, user)
    _published(page)
    custom_events_db.update(page, event={}, columns={"closed_at": None}, details=None)
    return organizer_event(owned_page(event_id, user), user)


@router.put("/api/events/{event_id}/list", response_model=OrganizerEvent)
def link_event_list(event_id: str, body: LinkEventListBody, user: User = Depends(current_user)) -> JsonObject:
    page = owned_page(event_id, user)
    require_writable(page, user)
    list_id = owned_list(body.list_id, user) if body.list_id else None
    custom_events_db.update(page, event={}, columns={"list_id": list_id}, details=None)
    return organizer_event(owned_page(event_id, user), user)


@router.post("/api/events/{event_id}/list/new", status_code=201, response_model=OrganizerEvent)
def new_event_list(event_id: str, user: User = Depends(current_user)) -> JsonObject:
    """Creates a list named after the event and links it. The free plan's list limit applies."""
    page = owned_page(event_id, user)
    require_writable(page, user)
    require_list_slot(user)
    created = db.create_list(user["id"], page["title"])
    custom_events_db.update(page, event={}, columns={"list_id": created["id"]}, details=None)
    return organizer_event(owned_page(event_id, user), user)


@router.delete("/api/events/{event_id}/guests/{guest_id}/message", response_model=OrganizerEvent)
def remove_guest_message(event_id: str, guest_id: str, user: User = Depends(current_user)) -> JsonObject:
    page = owned_page(event_id, user)
    if not custom_events_db.clear_message(page["id"], guest_id):
        raise HTTPException(404, "Resposta não encontrada.")
    return organizer_event(page, user)


@router.delete("/api/events/{event_id}/guests/{guest_id}", response_model=OrganizerEvent)
def remove_guest(event_id: str, guest_id: str, user: User = Depends(current_user)) -> JsonObject:
    page = owned_page(event_id, user)
    if not custom_events_db.delete_guest(page["id"], guest_id):
        raise HTTPException(404, "Resposta não encontrada.")
    return organizer_event(page, user)


# --- Daily crons (GitHub Actions), with the same secret as the price check ---


def _require_cron(secret_header: str | None) -> None:
    secret = (os.environ.get("WISHLY_CRON_SECRET") or "").strip()
    if not secret:
        raise HTTPException(404, "Não encontrado.")
    if not secret_header or not hmac.compare_digest(secret_header, secret):
        raise HTTPException(401, "Segredo inválido.")


DIGEST_BATCH = 200


def _owner_name(user_id: str) -> str | None:
    owner = db.get_user(user_id)
    if owner is None:
        return None
    return owner["display_name"] or (account_rules.first_name(owner["full_name"]) if owner["full_name"] else None)


def _digest_headers(event_id: str) -> dict[str, str]:
    one_click = event_digest_unsubscribe_url(event_id)
    if one_click is None:
        return {"List-Unsubscribe": f"<{web_base()}/eventos/{event_id}>"}
    return {"List-Unsubscribe": f"<{one_click}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}


def send_digests() -> int:
    """One e-mail per event with answers since its last summary. An event is marked only after the
    e-mail was accepted, so a failed one is tried again on the next run."""
    if not account_mail.configured():
        return 0
    web = web_base()
    sent = 0
    for page, email, news in custom_events_db.digest_due(DIGEST_BATCH):
        if not news:
            continue
        moment = datetime.now(timezone.utc).isoformat()
        message = event_mail.digest_email(page, news, name=_owner_name(page["owner_id"]), web=web)
        if account_mail.send_account_email(
            email,
            message,
            kind="event-digest",
            user_id=page["owner_id"],
            idempotency_key=f"event-digest/{page['id']}/{news[-1]['updated_at']}",
            headers=_digest_headers(page["id"]),
        ):
            custom_events_db.mark_digest_sent(page["id"], moment)
            sent += 1
    return sent


@router.post("/api/cron/event-digest", include_in_schema=False)
def event_digest(x_cron_secret: str | None = Header(default=None)) -> JsonObject:
    _require_cron(x_cron_secret)
    sent = send_digests()
    logger.info("event digest sent=%s", sent)
    return {"sent": sent}


@router.post("/api/cron/events-cleanup", include_in_schema=False)
def events_cleanup(x_cron_secret: str | None = Header(default=None)) -> JsonObject:
    """Deletes custom events past `delete_after` (drafts after 30 days); guests and pages cascade."""
    _require_cron(x_cron_secret)
    deleted = custom_events_db.delete_expired(db.utc_now())
    logger.info("events cleanup deleted=%s", deleted)
    return {"deleted": deleted}
