"""The account's plan: limits, what is in use, and the guards other routes call.

The guards answer 402 with a pt-BR message, so the clients can tell a plan limit from a bad request
and offer Wishly Plus. They never answer 401, which the web reads as an expired session.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import plan_db, plans
from app.auth import current_user
from app.rows import User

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


@router.get("/api/me/plan", response_model=PlanResponse)
def get_plan(user: User = Depends(current_user)) -> JsonObject:
    return plan_payload(user)
