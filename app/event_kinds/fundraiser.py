"""Vaquinha: what the money is for and the goal. The Pix key is required; the event date is the deadline.

`raised_cents` is marked by hand by the organizer: the money never passes through Wishly.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import custom_event_rules as rules
from app.event_kinds import Details, KindDef, merged

FIELDS = ("goal_text", "goal_cents", "raised_cents")


def clean(sent: Mapping[str, Any], current: Mapping[str, Any]) -> Details:
    values = merged(sent, current, FIELDS)
    return {
        "goal_text": rules.required_line(
            values["goal_text"], rules.MAX_LOCATION, "O objetivo", "Diga para que é a vaquinha."
        ),
        "goal_cents": rules.clean_cents(values["goal_cents"], "a meta", required=True),
        "raised_cents": rules.clean_cents(values["raised_cents"] or 0, "o valor arrecadado", allow_zero=True),
    }


KIND = KindDef(
    kind="vaquinha",
    label="Vaquinha",
    table="fundraiser_events",
    fields=FIELDS,
    clean=clean,
    pix_required=True,
    has_goal=True,
)
