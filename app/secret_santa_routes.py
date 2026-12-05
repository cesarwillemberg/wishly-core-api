"""Secret Santa: groups run by a Wishly account, joined by people without one.

Organizer routes (`/api/secret-santa/groups...`) need the account that owns the group; any other
group, or one past its `delete_after`, is a 404. They never return draw pairs, participant tokens
or e-mail addresses: the organizer must not be able to see who drew whom.

Like `account_routes.py`, this module publishes its models (`response_model=`) and never imports
`main.py`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict

from app import db, santa_db
from app import santa_rules as rules
from app.account_mail import send_account_email
from app.account_routes import clean_email, web_base
from app.santa_links import santa_image_path
from app.santa_mail import drawn_email, personal_link_email
from app.auth import current_user, optional_account
from app.limit import limit_santa_create, limit_santa_email, limit_santa_join
from app.affiliate import buy_url
from app.plan_routes import require_santa_people, require_santa_slot, santa_capacity
from app.rows import SantaGroup, SantaParticipant, SantaWish, User
from app.santa_draw import MIN_PEOPLE, DrawError

JsonObject = dict[str, Any]
router = APIRouter()
logger = logging.getLogger("wishly.santa")

_GROUP_NOT_FOUND = "Grupo não encontrado."


# --- Models ---


class Exclusion(BaseModel):
    giver_id: str
    receiver_id: str


class OrganizerParticipant(BaseModel):
    id: str
    name: str
    claimed: bool
    viewed: bool
    has_wishlist: bool
    # The organizer's own person in the group, tied to their account.
    is_me: bool


class OrganizerGroup(BaseModel):
    id: str
    slug: str
    name: str
    event_at: str | None
    budget_min_cents: int | None
    budget_max_cents: int | None
    allow_self_join: bool
    avoid_reciprocal: bool
    status: Literal["draft", "drawn"]
    draw_version: int
    relaxed: bool
    drawn_at: str | None
    delete_after: str
    created_at: str
    participants: list[OrganizerParticipant]
    exclusions: list[Exclusion]


class GroupSummary(BaseModel):
    id: str
    slug: str
    name: str
    event_at: str | None
    status: Literal["draft", "drawn"]
    delete_after: str
    joined: int
    total: int
    created_at: str


class GroupListResponse(BaseModel):
    groups: list[GroupSummary]


class CreateGroupBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    event_at: str | None = None
    budget_min_cents: int | None = None
    budget_max_cents: int | None = None
    allow_self_join: bool = True
    # Without a value: on when there are 4 people or more.
    avoid_reciprocal: bool | None = None
    participants: list[str] = []
    # (giver, receiver) positions in `participants`.
    exclusions: list[tuple[int, int]] = []
    # Position in `participants` of the organizer, who takes part through their account.
    organizer_index: int | None = None


class UpdateGroupBody(BaseModel):
    """Only the fields sent change. `event_at: null` removes the date."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    event_at: str | None = None
    budget_min_cents: int | None = None
    budget_max_cents: int | None = None
    allow_self_join: bool | None = None
    avoid_reciprocal: bool | None = None


class ParticipantBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None


class ExclusionsBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pairs: list[tuple[str, str]] = []


class PublicParticipant(BaseModel):
    id: str
    name: str
    claimed: bool


class PublicGroup(BaseModel):
    """What anyone with the group link sees. Never pairs, tokens or e-mails."""

    slug: str
    name: str
    event_at: str | None
    budget_min_cents: int | None
    budget_max_cents: int | None
    status: Literal["draft", "drawn"]
    draw_version: int
    delete_after: str
    # True when "Não achei meu nome" may add someone right now.
    allow_self_join: bool
    participants: list[PublicParticipant]


class ClaimBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    participant_id: str | None = None


class JoinBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None


class ClaimResponse(BaseModel):
    """`token` is shown only here. The API keeps only its SHA-256 digest. Null when the name was
    tied to the signed-in account instead: that person comes in through the session."""

    token: str | None
    participant_id: str


class TieAccountBody(BaseModel):
    """Sent through the signed-in BFF, which cannot forward custom headers, so the token is in the body."""

    model_config = ConfigDict(extra="ignore")

    participant_token: str | None = None


class Wish(BaseModel):
    id: str
    title: str
    url: str | None
    price_cents: int | None
    # The link a click opens, with the store's affiliate code (`app/affiliate.py`).
    buy_url: str | None = None


class LinkedItem(BaseModel):
    id: str
    name: str
    url: str | None
    price: float | None
    currency: str | None
    image: str | None
    buy_url: str | None = None


class LinkedList(BaseModel):
    name: str
    items: list[LinkedItem]


class MeInfo(BaseModel):
    id: str
    name: str
    has_email: bool
    wishes: list[Wish]
    list: LinkedList | None
    list_id: str | None


class ReceiverInfo(BaseModel):
    name: str
    wishes: list[Wish]
    list: LinkedList | None


class MeResponse(BaseModel):
    me: MeInfo
    group: PublicGroup
    # Saw the current draw.
    viewed: bool
    # Saw an earlier draw that has since been redone.
    seen_previous_version: bool
    # Only after the draw: the person this participant gives a gift to.
    receiver: ReceiverInfo | None
    # Came in through the Wishly session, not a personal link.
    via_account: bool
    # This person is the organizer, tied to their own account. They untie in the group panel
    # ("Não sou eu"), never through `DELETE .../me/account`.
    organizer: bool = False


class WishBody(BaseModel):
    """On PATCH, only the fields sent change; `url` or `price_cents` null removes them."""

    model_config = ConfigDict(extra="ignore")

    title: str | None = None
    url: str | None = None
    price_cents: int | None = None


class WishListResponse(BaseModel):
    wishes: list[Wish]


class SantaEmailBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: str | None = None
    # Must be true: the checkbox starts unticked and the person ticks it.
    consent: bool | None = None


class LinkListBody(BaseModel):
    """Sent through the signed-in BFF, which cannot forward custom headers, so the token is in the body."""

    model_config = ConfigDict(extra="ignore")

    participant_token: str | None = None
    list_id: str | None = None


class OwnParticipantBody(BaseModel):
    """The person who is the organizer, or null to say none of them is."""

    model_config = ConfigDict(extra="ignore")

    participant_id: str | None = None


class DrawBody(BaseModel):
    """`expected_version` is the `draw_version` the organizer saw, so two clicks draw only once."""

    model_config = ConfigDict(extra="ignore")

    expected_version: int
    redo: bool = False


# --- Helpers ---


def clean_names(values: list[str]) -> list[str]:
    names = [rules.clean_participant_name(value) for value in values]
    if len(names) > rules.MAX_PARTICIPANTS:
        raise HTTPException(400, f"O grupo pode ter no máximo {rules.MAX_PARTICIPANTS} pessoas.")
    seen: set[str] = set()
    for name in names:
        key = rules.name_key(name)
        if key in seen:
            raise HTTPException(400, f"Já tem alguém com o nome {name}.")
        seen.add(key)
    return names


def organizer_group(group: SantaGroup) -> JsonObject:
    people = santa_db.participants(group["id"])
    with_list = santa_db.wishlist_flags(group["id"])
    drawn = group["status"] == "drawn"
    return {
        "id": group["id"],
        "slug": group["slug"],
        "name": group["name"],
        "event_at": group["event_at"],
        "budget_min_cents": group["budget_min_cents"],
        "budget_max_cents": group["budget_max_cents"],
        "allow_self_join": group["allow_self_join"],
        "avoid_reciprocal": group["avoid_reciprocal"],
        "status": group["status"],
        "draw_version": group["draw_version"],
        "relaxed": group["relaxed"],
        "drawn_at": group["drawn_at"],
        "delete_after": group["delete_after"],
        "created_at": group["created_at"],
        "participants": [
            {
                "id": person["id"],
                "name": person["name"],
                "claimed": person["claimed_at"] is not None,
                "viewed": drawn and person["viewed_version"] == group["draw_version"],
                "has_wishlist": person["id"] in with_list,
                "is_me": person["user_id"] is not None and person["user_id"] == group["owner_id"],
            }
            for person in people
        ],
        "exclusions": [
            {"giver_id": giver, "receiver_id": receiver} for giver, receiver in santa_db.exclusions(group["id"])
        ],
    }


def owned_group(group_id: str, user: User) -> SantaGroup:
    found = santa_db.group_for_owner(group_id, user["id"])
    if found is None:
        raise HTTPException(404, _GROUP_NOT_FOUND)
    return found


def require_draft(group: SantaGroup) -> None:
    if group["status"] != "draft":
        raise HTTPException(409, "Reabra o grupo para editar.")


def owned_participant(group: SantaGroup, participant_id: str) -> SantaParticipant:
    found = santa_db.get_participant(group["id"], participant_id)
    if found is None:
        raise HTTPException(404, "Pessoa não encontrada.")
    return found


def _fresh_slug() -> str:
    for _ in range(12):
        slug = rules.new_slug()
        if not santa_db.slug_taken(slug):
            return slug
    raise HTTPException(500, "Não foi possível criar o link do grupo.")


# --- Organizer ---


@router.get("/api/secret-santa/groups", response_model=GroupListResponse)
def list_groups(user: User = Depends(current_user)) -> JsonObject:
    return {
        "groups": [
            {
                "id": group["id"],
                "slug": group["slug"],
                "name": group["name"],
                "event_at": group["event_at"],
                "status": group["status"],
                "delete_after": group["delete_after"],
                "joined": joined,
                "total": total,
                "created_at": group["created_at"],
            }
            for group, joined, total in santa_db.groups_for_owner(user["id"])
        ]
    }


@router.post("/api/secret-santa/groups", status_code=201, response_model=OrganizerGroup)
def create_group(
    body: CreateGroupBody, user: User = Depends(current_user), _: None = Depends(limit_santa_create)
) -> JsonObject:
    name = rules.clean_group_name(body.name)
    event_at = rules.clean_event_at(body.event_at)
    low, high = rules.clean_budget(body.budget_min_cents, body.budget_max_cents)
    names = clean_names(body.participants)
    pairs: list[tuple[int, int]] = []
    for giver, receiver in body.exclusions:
        if not (0 <= giver < len(names) and 0 <= receiver < len(names)) or giver == receiver:
            raise HTTPException(400, "Revise as restrições: escolha duas pessoas diferentes do grupo.")
        pairs.append((giver, receiver))
    if body.organizer_index is not None and not 0 <= body.organizer_index < len(names):
        raise HTTPException(400, "Escolha você entre as pessoas do grupo.")
    require_santa_slot(user)
    require_santa_people(user["id"], len(names))
    avoid = body.avoid_reciprocal if body.avoid_reciprocal is not None else len(names) >= 4
    group = santa_db.create_group(
        user["id"],
        _fresh_slug(),
        {
            "name": name,
            "event_at": event_at,
            "budget_min_cents": low,
            "budget_max_cents": high,
            "allow_self_join": body.allow_self_join,
            "avoid_reciprocal": avoid,
        },
        names,
        pairs,
        body.organizer_index,
    )
    return organizer_group(group)


@router.get("/api/secret-santa/groups/{group_id}", response_model=OrganizerGroup)
def get_group(group_id: str, user: User = Depends(current_user)) -> JsonObject:
    return organizer_group(owned_group(group_id, user))


@router.patch("/api/secret-santa/groups/{group_id}", response_model=OrganizerGroup)
def update_group(group_id: str, body: UpdateGroupBody, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    sent = body.model_fields_set
    changes: JsonObject = {}
    if "name" in sent:
        changes["name"] = rules.clean_group_name(body.name)
    if "event_at" in sent:
        event_at = rules.clean_event_at(body.event_at)
        changes["event_at"] = event_at
        changes["delete_after"] = rules.delete_after(event_at, group["created_at"])
    if "budget_min_cents" in sent or "budget_max_cents" in sent:
        low = body.budget_min_cents if "budget_min_cents" in sent else group["budget_min_cents"]
        high = body.budget_max_cents if "budget_max_cents" in sent else group["budget_max_cents"]
        changes["budget_min_cents"], changes["budget_max_cents"] = rules.clean_budget(low, high)
    if "allow_self_join" in sent and body.allow_self_join is not None:
        changes["allow_self_join"] = body.allow_self_join
    if "avoid_reciprocal" in sent and body.avoid_reciprocal is not None:
        changes["avoid_reciprocal"] = body.avoid_reciprocal
    santa_db.update_group(group["id"], changes)
    return organizer_group(owned_group(group_id, user))


@router.delete("/api/secret-santa/groups/{group_id}", status_code=204)
def delete_group(group_id: str, user: User = Depends(current_user)) -> Response:
    owned_group(group_id, user)
    santa_db.delete_group(group_id, user["id"])
    return Response(status_code=204)


@router.post("/api/secret-santa/groups/{group_id}/participants", status_code=201, response_model=OrganizerGroup)
def add_participant(group_id: str, body: ParticipantBody, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    require_draft(group)
    name = rules.clean_participant_name(body.name)
    require_santa_people(group["owner_id"], santa_db.participant_count(group["id"]) + 1, group["id"])
    if santa_db.name_taken(group["id"], name):
        raise HTTPException(409, f"Já tem alguém com o nome {name}.")
    santa_db.add_participant(group["id"], name)
    return organizer_group(group)


@router.patch("/api/secret-santa/groups/{group_id}/participants/{participant_id}", response_model=OrganizerGroup)
def rename_participant(
    group_id: str, participant_id: str, body: ParticipantBody, user: User = Depends(current_user)
) -> JsonObject:
    group = owned_group(group_id, user)
    person = owned_participant(group, participant_id)
    name = rules.clean_participant_name(body.name)
    if santa_db.name_taken(group["id"], name, except_id=person["id"]):
        raise HTTPException(409, f"Já tem alguém com o nome {name}.")
    santa_db.rename_participant(group["id"], person["id"], name)
    return organizer_group(group)


@router.delete("/api/secret-santa/groups/{group_id}/participants/{participant_id}", response_model=OrganizerGroup)
def remove_participant(group_id: str, participant_id: str, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    require_draft(group)
    person = owned_participant(group, participant_id)
    santa_db.remove_participant(group["id"], person["id"])
    return organizer_group(group)


@router.put("/api/secret-santa/groups/{group_id}/exclusions", response_model=OrganizerGroup)
def replace_exclusions(group_id: str, body: ExclusionsBody, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    require_draft(group)
    ids = {person["id"] for person in santa_db.participants(group["id"])}
    for giver, receiver in body.pairs:
        if giver not in ids or receiver not in ids or giver == receiver:
            raise HTTPException(400, "Revise as restrições: escolha duas pessoas diferentes do grupo.")
    santa_db.replace_exclusions(group["id"], body.pairs)
    return organizer_group(group)


def _impossible_message(error: DrawError, names: dict[str, str]) -> str:
    name = names.get(error.blocked_id or "")
    if name and error.blocked_role == "giver":
        return f"{name} não pode tirar ninguém. Tire uma restrição."
    if name and error.blocked_role == "receiver":
        return f"Ninguém pode tirar {name}. Tire uma restrição."
    return "Não dá para sortear com essas restrições. Tire alguma e tente de novo."


def _send_drawn_emails(group: SantaGroup, people: list[SantaParticipant], background: BackgroundTasks) -> None:
    """One notice per person who gave an address, per draw version. It never names who they drew."""
    web = web_base()
    link = f"{web}/g/{group['slug']}"
    for person in people:
        if not person["email"] or not person["email_consent_at"]:
            continue
        background.add_task(
            send_account_email,
            person["email"],
            drawn_email(group, name=person["name"], link=link, web=web),
            kind="santa-drawn",
            user_id=person["id"],
            idempotency_key=f"santa-draw/{group['id']}/{group['draw_version']}/{person['id']}",
        )


@router.post("/api/secret-santa/groups/{group_id}/draw", response_model=OrganizerGroup)
def draw_group(
    group_id: str, body: DrawBody, background: BackgroundTasks, user: User = Depends(current_user)
) -> JsonObject:
    group = owned_group(group_id, user)
    people = santa_db.participants(group["id"])
    if len(people) < MIN_PEOPLE:
        raise HTTPException(400, "Chame pelo menos 3 pessoas para sortear.")
    result = santa_db.run_draw(group["id"], body.expected_version, body.redo)
    if result is None:
        raise HTTPException(409, "O sorteio já foi feito. Atualize a página.")
    if isinstance(result, DrawError):
        raise HTTPException(400, _impossible_message(result, {person["id"]: person["name"] for person in people}))
    drawn = owned_group(group_id, user)
    _send_drawn_emails(drawn, people, background)
    return organizer_group(drawn)


@router.post("/api/secret-santa/groups/{group_id}/reopen", response_model=OrganizerGroup)
def reopen_group(group_id: str, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    if not santa_db.reopen(group["id"]):
        raise HTTPException(409, "O grupo já está aberto para editar.")
    return organizer_group(owned_group(group_id, user))


@router.put("/api/secret-santa/groups/{group_id}/me", response_model=OrganizerGroup)
def set_own_participant(group_id: str, body: OwnParticipantBody, user: User = Depends(current_user)) -> JsonObject:
    """ "Esse sou eu" / "Não sou eu": ties the organizer's account to a person of the group."""
    group = owned_group(group_id, user)
    if body.participant_id is not None:
        owned_participant(group, body.participant_id)
    if not santa_db.set_account_participant(group["id"], user["id"], body.participant_id):
        raise HTTPException(409, "Essa pessoa já entrou pelo link. Se for você, libere o nome antes.")
    return organizer_group(group)


@router.post("/api/secret-santa/groups/{group_id}/participants/{participant_id}/release", response_model=OrganizerGroup)
def release_participant(group_id: str, participant_id: str, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    person = owned_participant(group, participant_id)
    santa_db.release(group["id"], person["id"])
    return organizer_group(group)


# --- Participants (no account) ---

_LINK_GONE = "Esse link não está mais disponível."
_RELEASED = "Seu nome foi liberado. Escolha de novo."


def public_group(slug: str) -> SantaGroup:
    found = santa_db.group_by_slug(slug) if rules.valid_slug(slug) else None
    if found is None:
        raise HTTPException(404, _LINK_GONE)
    return found


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def participant_for(group: SantaGroup, token: str | None, account: User | None = None) -> SantaParticipant:
    """The participant holding `token` in this group, or else the one tied to `account`.

    A token always wins: the public BFF sends only the token and the signed-in BFF only the session.
    Anything else is the same 403.
    """
    if not token and account is not None:
        tied = santa_db.participant_by_account(group["id"], account["id"])
        if tied is not None:
            return tied
    if not token or len(token) > 200:
        raise HTTPException(403, _RELEASED)
    digest = token_digest(token)
    found = santa_db.participant_by_token(group["id"], digest)
    if found is None or not found["token_hash"] or not hmac.compare_digest(found["token_hash"], digest):
        raise HTTPException(403, _RELEASED)
    return found


def can_self_join(group: SantaGroup, count: int) -> bool:
    open_draft = group["allow_self_join"] and group["status"] == "draft"
    return open_draft and count < santa_capacity(group["owner_id"], group["id"])


def public_view(group: SantaGroup) -> JsonObject:
    people = sorted(santa_db.participants(group["id"]), key=lambda person: person["name_key"])
    return {
        "slug": group["slug"],
        "name": group["name"],
        "event_at": group["event_at"],
        "budget_min_cents": group["budget_min_cents"],
        "budget_max_cents": group["budget_max_cents"],
        "status": group["status"],
        "draw_version": group["draw_version"],
        "delete_after": group["delete_after"],
        "allow_self_join": can_self_join(group, len(people)),
        "participants": [
            {"id": person["id"], "name": person["name"], "claimed": person["claimed_at"] is not None}
            for person in people
        ],
    }


def wishes_of(person: SantaParticipant) -> list[JsonObject]:
    return [
        {
            "id": wish["id"],
            "title": wish["title"],
            "url": wish["url"],
            "price_cents": wish["price_cents"],
            "buy_url": buy_url(wish["url"]),
        }
        for wish in santa_db.wishes(person["id"])
    ]


def linked_list_of(group: SantaGroup, person: SantaParticipant) -> JsonObject | None:
    """The participant's Wishly list, without purchased items or anything about reservations."""
    list_id = person["wishlist_list_id"]
    found = santa_db.linked_list(list_id) if list_id else None
    if found is None:
        return None
    name, items = found
    return {
        "name": name,
        "items": [
            {
                "id": item["id"],
                "name": item["name"],
                # Old items without a link carry a placeholder URL; the web only links http(s).
                "url": item["url"] or None,
                "buy_url": buy_url(item["url"]),
                "price": item["price"],
                "currency": item["currency"],
                "image": santa_image_path(group["slug"], item["id"], item["image_url"]),
            }
            for item in items
        ],
    }


def me_payload(group: SantaGroup, person: SantaParticipant) -> JsonObject:
    drawn = group["status"] == "drawn"
    version = group["draw_version"]
    receiver: JsonObject | None = None
    if drawn:
        receiver_id = santa_db.receiver_of(group["id"], version, person["id"])
        found = santa_db.get_participant(group["id"], receiver_id) if receiver_id else None
        if found is not None:
            receiver = {"name": found["name"], "wishes": wishes_of(found), "list": linked_list_of(group, found)}
    return {
        "me": {
            "id": person["id"],
            "name": person["name"],
            "has_email": bool(person["email"]),
            "wishes": wishes_of(person),
            "list": linked_list_of(group, person),
            "list_id": person["wishlist_list_id"],
        },
        "group": public_view(group),
        "viewed": drawn and person["viewed_version"] == version,
        "seen_previous_version": drawn and 0 < person["viewed_version"] < version,
        # A person tied to an account has no token: they always come in through the session.
        "via_account": person["user_id"] is not None,
        "organizer": person["user_id"] is not None and person["user_id"] == group["owner_id"],
        "receiver": receiver,
    }


@router.get("/api/secret-santa/{slug}", response_model=PublicGroup)
def view_group(slug: str) -> JsonObject:
    return public_view(public_group(slug))


_ALREADY_IN = "Você já está neste grupo com a sua conta."


def _refuse_second_person(group: SantaGroup, account: User) -> None:
    if santa_db.participant_by_account(group["id"], account["id"]) is not None:
        raise HTTPException(409, _ALREADY_IN)


@router.post("/api/secret-santa/{slug}/claim", response_model=ClaimResponse)
def claim_name(
    slug: str,
    body: ClaimBody,
    account: User | None = Depends(optional_account),
    _: None = Depends(limit_santa_join),
) -> JsonObject:
    """With a session (the signed-in BFF, when the person ticks "Guardar na minha conta Wishly") the
    name is tied to the account and there is no token. Without one, a personal token as before."""
    group = public_group(slug)
    person = santa_db.get_participant(group["id"], body.participant_id or "")
    if person is None:
        raise HTTPException(404, "Esse nome não está mais no grupo.")
    if account is not None:
        _refuse_second_person(group, account)
        if not santa_db.claim_for_account(group["id"], person["id"], account["id"]):
            raise HTTPException(409, "Alguém acabou de escolher esse nome.")
        return {"token": None, "participant_id": person["id"]}
    token = secrets.token_urlsafe(24)
    if not santa_db.claim(group["id"], person["id"], token_digest(token)):
        raise HTTPException(409, "Alguém acabou de escolher esse nome.")
    return {"token": token, "participant_id": person["id"]}


@router.post("/api/secret-santa/{slug}/join", status_code=201, response_model=ClaimResponse)
def join_group(
    slug: str,
    body: JoinBody,
    account: User | None = Depends(optional_account),
    _: None = Depends(limit_santa_join),
) -> JsonObject:
    group = public_group(slug)
    name = rules.clean_participant_name(body.name)
    if group["status"] != "draft" or not group["allow_self_join"]:
        raise HTTPException(409, "O sorteio já saiu. Peça para o organizador incluir você.")
    # The organizer's plan sets the size; whoever joins by the link only learns that it is full.
    if santa_db.participant_count(group["id"]) >= santa_capacity(group["owner_id"], group["id"]):
        raise HTTPException(409, "O grupo está cheio. Avise o organizador.")
    if santa_db.name_taken(group["id"], name):
        raise HTTPException(409, "Já tem alguém com esse nome. Toque nele na lista.")
    if account is not None:
        _refuse_second_person(group, account)
        return {"token": None, "participant_id": santa_db.join_for_account(group["id"], name, account["id"])}
    token = secrets.token_urlsafe(24)
    participant_id = santa_db.join(group["id"], name, token_digest(token))
    return {"token": token, "participant_id": participant_id}


@router.post("/api/secret-santa/{slug}/me/account", response_model=MeResponse)
def tie_account(
    slug: str, body: TieAccountBody, user: User = Depends(current_user), _: None = Depends(limit_santa_join)
) -> JsonObject:
    """ "Salvar na minha conta": trades the personal token of this browser for the account, so the
    person opens their part signed in on any device. The token stops working."""
    group = public_group(slug)
    person = participant_for(group, body.participant_token)
    tied = santa_db.participant_by_account(group["id"], user["id"])
    if tied is not None and tied["id"] != person["id"]:
        raise HTTPException(409, _ALREADY_IN)
    if not santa_db.tie_token_to_account(
        group["id"], person["id"], token_digest(body.participant_token or ""), user["id"]
    ):
        raise HTTPException(409, _ALREADY_IN)
    updated = santa_db.get_participant(group["id"], person["id"])
    assert updated is not None
    return me_payload(group, updated)


@router.delete("/api/secret-santa/{slug}/me/account", response_model=ClaimResponse)
def untie_account(slug: str, user: User = Depends(current_user), _: None = Depends(limit_santa_join)) -> JsonObject:
    """ "Remover da minha conta": the person gets a new personal token for this browser and keeps
    their part (wishes, draw, e-mail). The linked Wishly list goes, since it belongs to the account."""
    group = public_group(slug)
    person = santa_db.participant_by_account(group["id"], user["id"])
    if person is None:
        raise HTTPException(404, "Você não está neste grupo pela sua conta.")
    if group["owner_id"] == user["id"]:
        raise HTTPException(409, "Você organiza este grupo. Use “Não sou eu” no painel do grupo.")
    token = secrets.token_urlsafe(24)
    if not santa_db.untie_to_token(person["id"], user["id"], token_digest(token)):
        raise HTTPException(409, "Não foi possível agora. Atualize a página.")
    return {"token": token, "participant_id": person["id"]}


@router.get("/api/secret-santa/{slug}/me", response_model=MeResponse)
def my_view(
    slug: str, x_participant_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> JsonObject:
    group = public_group(slug)
    return me_payload(group, participant_for(group, x_participant_token, account))


@router.post("/api/secret-santa/{slug}/me/viewed", response_model=MeResponse)
def mark_viewed(
    slug: str, x_participant_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> JsonObject:
    group = public_group(slug)
    person = participant_for(group, x_participant_token, account)
    if group["status"] != "drawn":
        raise HTTPException(409, "O sorteio ainda não saiu.")
    santa_db.mark_viewed(person["id"], group["draw_version"])
    updated = santa_db.get_participant(group["id"], person["id"])
    assert updated is not None
    return me_payload(group, updated)


# --- The participant's own wishes ---


def _my_wish(person: SantaParticipant, wish_id: str) -> SantaWish:
    found = santa_db.get_wish(person["id"], wish_id)
    if found is None:
        raise HTTPException(404, "Item não encontrado.")
    return found


@router.get("/api/secret-santa/{slug}/me/wishes", response_model=WishListResponse)
def list_wishes(
    slug: str, x_participant_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> JsonObject:
    person = participant_for(public_group(slug), x_participant_token, account)
    return {"wishes": wishes_of(person)}


@router.post("/api/secret-santa/{slug}/me/wishes", status_code=201, response_model=WishListResponse)
def add_wish(
    slug: str,
    body: WishBody,
    x_participant_token: str | None = Header(default=None),
    account: User | None = Depends(optional_account),
) -> JsonObject:
    person = participant_for(public_group(slug), x_participant_token, account)
    title = rules.clean_wish_title(body.title)
    url = rules.clean_wish_url(body.url)
    price = rules.clean_wish_price(body.price_cents)
    if len(santa_db.wishes(person["id"])) >= rules.MAX_WISHES:
        raise HTTPException(409, f"Você chegou ao limite de {rules.MAX_WISHES} itens.")
    santa_db.add_wish(person["id"], title, url, price)
    return {"wishes": wishes_of(person)}


@router.patch("/api/secret-santa/{slug}/me/wishes/{wish_id}", response_model=WishListResponse)
def update_wish(
    slug: str,
    wish_id: str,
    body: WishBody,
    x_participant_token: str | None = Header(default=None),
    account: User | None = Depends(optional_account),
) -> JsonObject:
    person = participant_for(public_group(slug), x_participant_token, account)
    wish = _my_wish(person, wish_id)
    sent = body.model_fields_set
    title = rules.clean_wish_title(body.title) if "title" in sent else wish["title"]
    url = rules.clean_wish_url(body.url) if "url" in sent else wish["url"]
    price = rules.clean_wish_price(body.price_cents) if "price_cents" in sent else wish["price_cents"]
    santa_db.update_wish(wish["id"], title, url, price)
    return {"wishes": wishes_of(person)}


@router.delete("/api/secret-santa/{slug}/me/wishes/{wish_id}", response_model=WishListResponse)
def delete_wish(
    slug: str,
    wish_id: str,
    x_participant_token: str | None = Header(default=None),
    account: User | None = Depends(optional_account),
) -> JsonObject:
    person = participant_for(public_group(slug), x_participant_token, account)
    santa_db.delete_wish(_my_wish(person, wish_id)["id"])
    return {"wishes": wishes_of(person)}


# --- A Wishly list as the participant's wishes ---


@router.put("/api/secret-santa/{slug}/me/list", response_model=MeResponse)
def link_list(slug: str, body: LinkListBody, user: User = Depends(current_user)) -> JsonObject:
    """Needs the Wishly session (the list must be the account's own) and the participant token, or only
    the session when the account is tied to a person of the group."""
    group = public_group(slug)
    person = participant_for(group, body.participant_token, user)
    if not body.list_id or db.get_owned_list(body.list_id, user["id"]) is None:
        raise HTTPException(404, "Lista não encontrada.")
    santa_db.set_linked_list(person["id"], body.list_id)
    updated = santa_db.get_participant(group["id"], person["id"])
    assert updated is not None
    return me_payload(group, updated)


@router.delete("/api/secret-santa/{slug}/me/list", response_model=MeResponse)
def unlink_list(
    slug: str, x_participant_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> JsonObject:
    group = public_group(slug)
    person = participant_for(group, x_participant_token, account)
    santa_db.set_linked_list(person["id"], None)
    updated = santa_db.get_participant(group["id"], person["id"])
    assert updated is not None
    return me_payload(group, updated)


# --- E-mail for the personal link and the draw notice ---


@router.put("/api/secret-santa/{slug}/me/email", response_model=MeResponse)
def save_email(
    slug: str,
    body: SantaEmailBody,
    background: BackgroundTasks,
    x_participant_token: str | None = Header(default=None),
    account: User | None = Depends(optional_account),
    _: None = Depends(limit_santa_email),
) -> JsonObject:
    group = public_group(slug)
    person = participant_for(group, x_participant_token, account)
    if person["user_id"] is not None:
        raise HTTPException(409, "Você entra pela sua conta do Wishly.")
    if body.consent is not True:
        raise HTTPException(400, "Marque a opção para receber por e-mail.")
    email = clean_email(body.email)
    santa_db.set_email(person["id"], email)
    assert x_participant_token is not None
    web = web_base()
    # The fragment never reaches a server, so the token stays out of every access log.
    link = f"{web}/g/{group['slug']}#p={x_participant_token}"
    background.add_task(
        send_account_email,
        email,
        personal_link_email(group, name=person["name"], link=link, web=web),
        kind="santa-link",
        user_id=person["id"],
        idempotency_key=f"santa-link/{person['id']}/{token_digest(x_participant_token)[:16]}/{token_digest(email)[:8]}",
    )
    updated = santa_db.get_participant(group["id"], person["id"])
    assert updated is not None
    return me_payload(group, updated)


@router.delete("/api/secret-santa/{slug}/me/email", response_model=MeResponse)
def remove_email(
    slug: str, x_participant_token: str | None = Header(default=None), account: User | None = Depends(optional_account)
) -> JsonObject:
    group = public_group(slug)
    person = participant_for(group, x_participant_token, account)
    santa_db.set_email(person["id"], None)
    updated = santa_db.get_participant(group["id"], person["id"])
    assert updated is not None
    return me_payload(group, updated)


# --- Retention ---


@router.post("/api/cron/santa-cleanup", include_in_schema=False)
def santa_cleanup(x_cron_secret: str | None = Header(default=None)) -> JsonObject:
    """Daily, from GitHub Actions. Same secret as the price check; 404 while it is not configured."""
    secret = (os.environ.get("WISHLY_CRON_SECRET") or "").strip()
    if not secret:
        raise HTTPException(404, "Não encontrado.")
    if not x_cron_secret or not hmac.compare_digest(x_cron_secret, secret):
        raise HTTPException(401, "Segredo inválido.")
    deleted = santa_db.delete_expired_groups(db.utc_now())
    logger.info("santa cleanup deleted=%s", deleted)
    return {"deleted": deleted}
