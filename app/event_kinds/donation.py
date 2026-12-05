"""Doação: the cause, where to drop items off and an optional goal. Pix is optional."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import custom_event_rules as rules
from app.event_kinds import Details, KindDef, merged

FIELDS = ("cause", "drop_off", "goal_cents", "raised_cents")


def clean(sent: Mapping[str, Any], current: Mapping[str, Any]) -> Details:
    values = merged(sent, current, FIELDS)
    return {
        "cause": rules.required_line(values["cause"], rules.MAX_LOCATION, "A causa", "Diga qual é a causa."),
        "drop_off": rules.clean_line(values["drop_off"], rules.MAX_LOCATION, "O ponto de entrega"),
        "goal_cents": rules.clean_cents(values["goal_cents"], "a meta"),
        "raised_cents": rules.clean_cents(values["raised_cents"] or 0, "o valor arrecadado", allow_zero=True),
    }


KIND = KindDef(kind="doacao", label="Doação", table="donation_events", fields=FIELDS, clean=clean, has_goal=True)
