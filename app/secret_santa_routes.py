"""Secret Santa: groups run by a Wishly account, joined by people without one.

Organizer routes (`/api/secret-santa/groups...`) need the account that owns the group; any other
group, or one past its `delete_after`, is a 404. They never return draw pairs, participant tokens
or e-mail addresses: the organizer must not be able to see who drew whom.

Like `account_routes.py`, this module publishes its models (`response_model=`) and never imports
`main.py`.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from app import santa_db
from app import santa_rules as rules
from app.auth import current_user
from app.limit import limit_santa_create
from app.rows import SantaGroup, User

JsonObject = dict[str, Any]
router = APIRouter()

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
    )
    return organizer_group(group)


@router.get("/api/secret-santa/groups/{group_id}", response_model=OrganizerGroup)
def get_group(group_id: str, user: User = Depends(current_user)) -> JsonObject:
    return organizer_group(owned_group(group_id, user))
