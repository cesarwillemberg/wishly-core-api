"""The account's plan: limits, what is in use, and the guards other routes call.

The guards answer 402 with a pt-BR message, so the clients can tell a plan limit from a bad request
and offer Wishly Plus. They never answer 401, which the web reads as an expired session.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import db, plan_db, plans
from app.auth import current_user
from app.rows import User
from app.santa_rules import MAX_PARTICIPANTS

JsonObject = dict[str, Any]

router = APIRouter()


class PlanLimits(BaseModel):
    own_lists: int | None
    shared_lists: int | None
    memberships: int | None
    santa_groups: int | None
    santa_people: int


class PlanUsage(BaseModel):
    own_lists: int
    shared_lists: int
    memberships: int
    santa_groups: int


class PlanResponse(BaseModel):
    plan: Literal["free", "plus"]
    # False until WISHLY_PLANS_START is reached: nothing is limited yet.
    enforced: bool
    # Account made before the plans started: keeps what it has, never becomes read-only.
    legacy: bool
    plus_status: str | None
    plus_until: str | None
    limits: PlanLimits
    usage: PlanUsage


def limit_reached(kind: plans.LimitKind, message: str | None = None) -> HTTPException:
    return HTTPException(402, message or plans.LIMIT_MESSAGES[kind])


def plan_payload(user: User) -> JsonObject:
    now = plans.now_utc()
    limits = plans.limits_for(user, now)
    return {
        "plan": plans.plan_of(user, now),
        "enforced": plans.enforced(now),
        "legacy": plans.is_legacy(user),
        "plus_status": user["plus_status"],
        "plus_until": user["plus_until"],
        "limits": {
            "own_lists": limits.own_lists,
            "shared_lists": limits.shared_lists,
            "memberships": limits.memberships,
            "santa_groups": limits.santa_groups,
            "santa_people": limits.santa_people,
        },
        "usage": plan_db.usage(user["id"]),
    }


def require_list_slot(user: User) -> None:
    """Before creating a list: the free plan owns at most `FREE_OWN_LISTS`, "Minha lista" included."""
    limit = plans.limits_for(user).own_lists
    if not plans.within(limit, plan_db.own_list_count(user["id"])):
        raise limit_reached("own_lists")


INVITEE_FULL = (
    "Essa pessoa já participa de outra lista no plano grátis. Ela precisa sair da outra lista ou assinar o Wishly Plus."
)


def require_share_slot(list_id: str, user: User) -> None:
    """Before anything that shares an own list. A list already shared does not count against itself."""
    limit = plans.limits_for(user).shared_lists
    if limit is None or plan_db.is_shared(list_id):
        return
    if len(plan_db.shared_list_ids(user["id"])) >= limit:
        raise limit_reached("shared_lists")


def require_member_slot(list_id: str, member: User, *, added_by_owner: bool = False) -> None:
    """Before `member` joins someone else's list. The member's plan decides; a role change is free.

    When the owner adds the person, the owner cannot fix it by subscribing, so the answer is a 409
    that says the limit is the other person's.
    """
    limit = plans.limits_for(member).memberships
    if limit is None or plan_db.is_member(list_id, member["id"]):
        return
    if len(plan_db.membership_ids(member["id"])) >= limit:
        if added_by_owner:
            raise HTTPException(409, INVITEE_FULL)
        raise limit_reached("memberships")


def require_santa_slot(user: User) -> None:
    """Before organizing a secret Santa: the free plan runs one live group at a time."""
    limit = plans.limits_for(user).santa_groups
    if not plans.within(limit, plan_db.active_santa_count(user["id"])):
        raise limit_reached("santa_groups")


def santa_capacity(owner_id: str) -> int:
    """How many people a group can hold. The organizer's plan decides, for everyone who joins."""
    owner = db.get_user(owner_id)
    if owner is None:
        return MAX_PARTICIPANTS
    return plans.limits_for(owner).santa_people


def require_santa_people(owner_id: str, count: int) -> None:
    """For the organizer: a group of `count` people must fit. Past the plan's size it is a 402."""
    capacity = santa_capacity(owner_id)
    if count <= capacity:
        return
    if capacity < MAX_PARTICIPANTS:
        raise limit_reached("santa_people")
    raise HTTPException(409, f"O grupo já tem {MAX_PARTICIPANTS} pessoas.")


@router.get("/api/me/plan", response_model=PlanResponse)
def get_plan(user: User = Depends(current_user)) -> JsonObject:
    return plan_payload(user)
