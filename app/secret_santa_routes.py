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
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict

from app import santa_db
from app import santa_rules as rules
from app.auth import current_user
from app.limit import limit_santa_create
from app.rows import SantaGroup, SantaParticipant, User
from app.santa_draw import MIN_PEOPLE, DrawError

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
    if santa_db.participant_count(group["id"]) >= rules.MAX_PARTICIPANTS:
        raise HTTPException(409, f"O grupo já tem {rules.MAX_PARTICIPANTS} pessoas.")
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


@router.post("/api/secret-santa/groups/{group_id}/draw", response_model=OrganizerGroup)
def draw_group(group_id: str, body: DrawBody, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    people = santa_db.participants(group["id"])
    if len(people) < MIN_PEOPLE:
        raise HTTPException(400, "Chame pelo menos 3 pessoas para sortear.")
    result = santa_db.run_draw(group["id"], body.expected_version, body.redo)
    if result is None:
        raise HTTPException(409, "O sorteio já foi feito. Atualize a página.")
    if isinstance(result, DrawError):
        raise HTTPException(400, _impossible_message(result, {person["id"]: person["name"] for person in people}))
    return organizer_group(owned_group(group_id, user))


@router.post("/api/secret-santa/groups/{group_id}/reopen", response_model=OrganizerGroup)
def reopen_group(group_id: str, user: User = Depends(current_user)) -> JsonObject:
    group = owned_group(group_id, user)
    if not santa_db.reopen(group["id"]):
        raise HTTPException(409, "O grupo já está aberto para editar.")
    return organizer_group(owned_group(group_id, user))
