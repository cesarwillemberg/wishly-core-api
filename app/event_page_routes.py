"""The public page of a custom event (`/e/{slug}` on the site): read it, answer, leave a message and
reserve items of the linked list. No account needed.

A guest without an account gets a personal token once, in the answer to `POST .../guests`; the API
keeps only its SHA-256 digest and the participant sends it back in `X-Guest-Token`. A guest signed in
to Wishly is tied to the account instead and comes back through the session; a token always wins.
A draft, an expired event and a bad slug answer the same 404.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict

from app import custom_events_db, db
from app import custom_event_rules as rules
from app.affiliate import buy_url
from app.auth import current_user, optional_account
from app.custom_event_routes import GuestCounts, KindFields, PixInfo, pix_info
from app.email_links import image_version
from app.event_kinds import KINDS
from app.limit import limit_event_guest
from app.rows import EventGuest, EventPage, GuestAnswer, Item, User

JsonObject = dict[str, Any]
router = APIRouter()
logger = logging.getLogger("wishly.events")

LINK_GONE = "Esse link não está mais disponível."
CLOSED = "As respostas deste evento foram encerradas."
_NOT_YOU = "Não encontramos a sua resposta neste navegador. Responda de novo."
_ALREADY_IN = "Você já respondeu este evento com a sua conta."


class PublicGuest(BaseModel):
    name: str
    answer: Literal["going", "maybe"]


class PublicMessage(BaseModel):
    name: str
    message: str
    at: str


class EventItem(BaseModel):
    id: str
    name: str
    url: str | None
    buy_url: str | None
    price: float | None
    currency: str | None
    # API path of the photo (no origin), or null.
    image: str | None
    note: str | None
    quantity: int | None
    reserved: bool
    # Reserved by this browser (its claim token was sent in `X-Claims`).
    mine: bool
    reserved_label: str | None


class EventList(BaseModel):
    name: str
    reservations_enabled: bool
    items: list[EventItem]


class PublicEvent(BaseModel):
    """What anyone with the link sees. Never tokens, e-mails or accounts. Who answered and the messages
    only when the organizer turned "Mostrar quem confirmou" or "Mostrar recados" on."""

    slug: str
    kind: Literal["cha_de_bebe", "aniversario", "vaquinha", "ajuda", "doacao", "outro"]
    kind_label: str
    custom_label: str | None
    title: str
    starts_at: str | None
    location: str | None
    description: str | None
    details: KindFields
    organizer_name: str | None
    pix: PixInfo | None
    # The organizer stopped taking answers.
    closed: bool
    counts: GuestCounts | None
    guests: list[PublicGuest] | None
    messages: list[PublicMessage] | None
    list: EventList | None
    delete_after: str


class GuestInfo(BaseModel):
    id: str
    name: str
    answer: Literal["going", "maybe", "not_going"]
    message: str | None
    # Came in through the Wishly session, not a personal token.
    via_account: bool


class GuestClaim(BaseModel):
    """`token` is shown only here; the API keeps only its digest. Null when the answer was tied to the
    signed-in account instead."""

    token: str | None
    guest: GuestInfo


class GuestBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    answer: str | None = None
    message: str | None = None


class GuestPatch(BaseModel):
    """Only the fields sent change. `message: null` removes it."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    answer: str | None = None
    message: str | None = None


class TieGuestBody(BaseModel):
    """Sent through the signed-in BFF, which cannot forward custom headers, so the token is in the body."""

    model_config = ConfigDict(extra="ignore")

    guest_token: str | None = None


class ReserveEventItemBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None


class ReservationClaim(BaseModel):
    claim_token: str
    reserved_label: str | None


# --- Helpers ---


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def public_page(slug: str) -> EventPage:
    found = custom_events_db.published_by_slug(slug) if rules.valid_slug(slug) else None
    if found is None:
        raise HTTPException(404, LINK_GONE)
    return found


def guest_for(page: EventPage, token: str | None, account: User | None = None) -> EventGuest:
    """The guest holding `token` on this page, or else the one tied to `account`. Anything else is 403."""
    if not token and account is not None:
        tied = custom_events_db.guest_by_account(page["id"], account["id"])
        if tied is not None:
            return tied
    if not token or len(token) > 200:
        raise HTTPException(403, _NOT_YOU)
    digest = token_digest(token)
    found = custom_events_db.guest_by_token(page["id"], digest)
    if found is None or not found["token_hash"] or not hmac.compare_digest(found["token_hash"], digest):
        raise HTTPException(403, _NOT_YOU)
    return found


def guest_info(guest: EventGuest) -> JsonObject:
    return {
        "id": guest["id"],
        "name": guest["name"],
        "answer": guest["answer"],
        "message": guest["message"],
        "via_account": guest["user_id"] is not None,
    }


def _claims(header: str | None) -> dict[str, str]:
    found: dict[str, str] = {}
    for part in (header or "").split(","):
        item_id, _, token = part.partition(":")
        if item_id.strip() and token.strip():
            found[item_id.strip()] = token.strip()
    return found


def _claim_matches(item: Item, token: str | None) -> bool:
    stored = item["reserved_token_hash"]
    if not token or not stored:
        return False
    return hmac.compare_digest(token_digest(token), stored)


def image_path(page: EventPage, item: Item) -> str | None:
    if not item["image_url"]:
        return None
    return f"/api/event-pages/{page['slug']}/items/{item['id']}/image?v={image_version(item['image_url'])}"


def _items(page: EventPage, claims: dict[str, str]) -> JsonObject | None:
    found = custom_events_db.linked_list(page["list_id"]) if page["list_id"] else None
    if found is None:
        return None
    name, enabled, items = found
    return {
        "name": name,
        "reservations_enabled": enabled,
        "items": [
            {
                "id": item["id"],
                "name": item["name"],
                # Old items without a link carry a placeholder URL; the web only links http(s).
                "url": item["url"] or None,
                "buy_url": buy_url(item["url"]),
                "price": item["price"],
                "currency": item["currency"],
                "image": image_path(page, item),
                "note": item["note"],
                "quantity": item["quantity"],
                "reserved": item["reserved"],
                "mine": _claim_matches(item, claims.get(item["id"])),
                # Like a shared list: the name someone left, never who they are.
                "reserved_label": item["reserved_label"] if item["reserved"] and not item["reserved_by"] else None,
            }
            for item in items
        ],
    }


def _organizer_name(owner_id: str) -> str | None:
    owner = db.get_user(owner_id)
    return owner["display_name"] if owner else None


def public_view(page: EventPage, claims: dict[str, str] | None = None) -> JsonObject:
    people = custom_events_db.guests(page["id"]) if page["show_guests"] or page["show_messages"] else []
    counts = {"going": 0, "maybe": 0, "not_going": 0}
    for guest in people:
        counts[guest["answer"]] += 1
    return {
        "slug": page["slug"],
        "kind": page["kind"],
        "kind_label": KINDS[page["kind"]].label,
        "custom_label": page["custom_label"],
        "title": page["title"],
        "starts_at": page["starts_at"],
        "location": page["location"],
        "description": page["description"],
        "details": page["details"],
        "organizer_name": _organizer_name(page["owner_id"]),
        "pix": pix_info(page),
        "closed": page["closed_at"] is not None,
        "counts": counts if page["show_guests"] else None,
        "guests": (
            [{"name": guest["name"], "answer": guest["answer"]} for guest in people if guest["answer"] != "not_going"]
            if page["show_guests"]
            else None
        ),
        "messages": (
            [
                {"name": guest["name"], "message": guest["message"], "at": guest["message_at"] or guest["updated_at"]}
                for guest in sorted(people, key=lambda entry: entry["message_at"] or "", reverse=True)
                if guest["message"]
            ]
            if page["show_messages"]
            else None
        ),
        "list": _items(page, claims or {}),
        "delete_after": page["delete_after"],
    }


_ANSWER_TEXT: dict[GuestAnswer, str] = {
    "going": "{name} confirmou presença em {title}.",
    "maybe": "{name} respondeu “Talvez” em {title}.",
    "not_going": "{name} avisou que não vai em {title}.",
}


def notify_owner(page: EventPage, name: str, *, answer: GuestAnswer | None, message: bool) -> None:
    """The bell of the organizer. Best effort: a failed notice never blocks the answer."""
    try:
        if answer is not None:
            body = _ANSWER_TEXT[answer].format(name=name, title=page["title"])
            db.add_notification(
                page["owner_id"], "event_answer", page["title"], body, item_id=None, list_id=None, event_id=page["id"]
            )
        if message:
            db.add_notification(
                page["owner_id"],
                "event_message",
                page["title"],
                f"{name} deixou um recado em {page['title']}.",
                item_id=None,
                list_id=None,
                event_id=page["id"],
            )
    except Exception:
        logger.exception("event notification skipped event=%s", page["id"])


def _open(page: EventPage) -> None:
    if page["closed_at"]:
        raise HTTPException(409, CLOSED)


# --- Routes ---


@router.get("/api/event-pages/{slug}", response_model=PublicEvent)
def view_event(slug: str, x_claims: str | None = Header(default=None)) -> JsonObject:
    return public_view(public_page(slug), _claims(x_claims))


@router.post("/api/event-pages/{slug}/guests", status_code=201, response_model=GuestClaim)
def answer_event(
    slug: str,
    body: GuestBody,
    account: User | None = Depends(optional_account),
    _: None = Depends(limit_event_guest),
) -> JsonObject:
    """With a session (the signed-in BFF, when the person ticks "Guardar na minha conta Wishly") the
    answer is tied to the account and there is no token. Without one, a personal token."""
    page = public_page(slug)
    _open(page)
    name = rules.clean_guest_name(body.name)
    answer = rules.clean_answer(body.answer)
    message = rules.clean_message(body.message)
    if account is not None:
        if account["id"] == page["owner_id"]:
            raise HTTPException(409, "Você organiza este evento. Acompanhe as respostas no painel.")
        if custom_events_db.guest_by_account(page["id"], account["id"]) is not None:
            raise HTTPException(409, _ALREADY_IN)
    if custom_events_db.guest_count(page["id"]) >= rules.MAX_GUESTS:
        raise HTTPException(409, "Este evento já está cheio. Avise quem organiza.")
    if custom_events_db.name_taken(page["id"], name):
        raise HTTPException(409, "Já tem alguém com esse nome. Use também o sobrenome.")
    token = None if account is not None else secrets.token_urlsafe(24)
    guest_id = custom_events_db.add_guest(
        page["id"],
        name,
        answer,
        message,
        token_hash=token_digest(token) if token else None,
        user_id=account["id"] if account is not None else None,
    )
    notify_owner(page, name, answer=answer, message=bool(message))
    created = custom_events_db.guest(page["id"], guest_id)
    assert created is not None
    return {"token": token, "guest": guest_info(created)}


@router.get("/api/event-pages/{slug}/me", response_model=GuestInfo)
def my_answer(
    slug: str, x_guest_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> JsonObject:
    page = public_page(slug)
    return guest_info(guest_for(page, x_guest_token, account))


@router.patch("/api/event-pages/{slug}/me", response_model=GuestInfo)
def change_answer(
    slug: str,
    body: GuestPatch,
    x_guest_token: str | None = Header(default=None),
    account: User | None = Depends(optional_account),
    _: None = Depends(limit_event_guest),
) -> JsonObject:
    page = public_page(slug)
    guest = guest_for(page, x_guest_token, account)
    _open(page)
    sent = body.model_fields_set
    changes: dict[str, Any] = {}
    if "name" in sent:
        name = rules.clean_guest_name(body.name)
        if custom_events_db.name_taken(page["id"], name, except_id=guest["id"]):
            raise HTTPException(409, "Já tem alguém com esse nome. Use também o sobrenome.")
        changes["name"] = name
    if "answer" in sent:
        changes["answer"] = rules.clean_answer(body.answer)
    if "message" in sent:
        changes["message"] = rules.clean_message(body.message)
    custom_events_db.update_guest(guest["id"], changes)
    answer = changes.get("answer")
    new_message = changes.get("message")
    notify_owner(
        page,
        changes.get("name", guest["name"]),
        answer=answer if answer is not None and answer != guest["answer"] else None,
        message=bool(new_message) and new_message != guest["message"],
    )
    updated = custom_events_db.guest(page["id"], guest["id"])
    assert updated is not None
    return guest_info(updated)


@router.delete("/api/event-pages/{slug}/me", status_code=204)
def remove_answer(
    slug: str, x_guest_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> Response:
    page = public_page(slug)
    guest = guest_for(page, x_guest_token, account)
    custom_events_db.delete_guest(page["id"], guest["id"])
    return Response(status_code=204)


@router.post("/api/event-pages/{slug}/me/account", response_model=GuestInfo)
def tie_answer(
    slug: str, body: TieGuestBody, user: User = Depends(current_user), _: None = Depends(limit_event_guest)
) -> JsonObject:
    """ "Salvar na minha conta": trades this browser's token for the account. The token stops working."""
    page = public_page(slug)
    guest = guest_for(page, body.guest_token)
    tied = custom_events_db.guest_by_account(page["id"], user["id"])
    if tied is not None and tied["id"] != guest["id"]:
        raise HTTPException(409, _ALREADY_IN)
    if user["id"] == page["owner_id"]:
        raise HTTPException(409, "Você organiza este evento. Acompanhe as respostas no painel.")
    if not custom_events_db.tie_token_to_account(guest["id"], token_digest(body.guest_token or ""), user["id"]):
        raise HTTPException(409, _ALREADY_IN)
    updated = custom_events_db.guest(page["id"], guest["id"])
    assert updated is not None
    return guest_info(updated)


@router.post("/api/event-pages/{slug}/items/{item_id}/reservation", response_model=ReservationClaim)
def reserve_event_item(
    slug: str, item_id: str, body: ReserveEventItemBody, _: None = Depends(limit_event_guest)
) -> JsonObject:
    """The same reservation as on a shared list, written to the item; the list needs no public link.
    Stays open on a closed event: gifts are still bought."""
    page = public_page(slug)
    item = custom_events_db.item_on_page(page, item_id)
    if item is None:
        raise HTTPException(404, "Item não encontrado.")
    found = custom_events_db.linked_list(page["list_id"] or "")
    if found is None or not found[1]:
        raise HTTPException(403, "Reservas estão desligadas nesta lista.")
    if item["reserved"]:
        raise HTTPException(409, "Alguém já marcou este item.")
    label = " ".join((body.name or "").split())[:80] or None
    claim = secrets.token_urlsafe(24)
    db.update_item(
        item_id,
        {
            "reserved_label": label,
            "reserved_token_hash": token_digest(claim),
            "reserved_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return {"claim_token": claim, "reserved_label": label}


@router.delete("/api/event-pages/{slug}/items/{item_id}/reservation", status_code=204)
def clear_event_reservation(slug: str, item_id: str, x_claim_token: str | None = Header(default=None)) -> Response:
    page = public_page(slug)
    item = custom_events_db.item_on_page(page, item_id)
    if item is None:
        raise HTTPException(404, "Item não encontrado.")
    if not _claim_matches(item, x_claim_token):
        raise HTTPException(403, "Só quem reservou pode desmarcar.")
    db.update_item(item_id, {"reserved_label": None, "reserved_token_hash": None, "reserved_at": None})
    return Response(status_code=204)
