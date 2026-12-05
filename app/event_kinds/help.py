"""Ajuda: who it is for and why, an optional goal. The Pix key is required; needed items go on the list."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import custom_event_rules as rules
from app.event_kinds import Details, KindDef, merged

FIELDS = ("beneficiary", "reason", "goal_cents", "raised_cents")
MAX_REASON = 500


def clean(sent: Mapping[str, Any], current: Mapping[str, Any]) -> Details:
    values = merged(sent, current, FIELDS)
    reason = rules.clean_text(values["reason"], MAX_REASON, "O motivo")
    if reason is None:
        raise ValueError("Conte o motivo do pedido de ajuda.")
    return {
        "beneficiary": rules.required_line(
            values["beneficiary"], rules.MAX_GUEST_NAME, "O nome", "Diga para quem é a ajuda."
        ),
        "reason": reason,
        "goal_cents": rules.clean_cents(values["goal_cents"], "a meta"),
        "raised_cents": rules.clean_cents(values["raised_cents"] or 0, "o valor arrecadado", allow_zero=True),
    }


KIND = KindDef(
    kind="ajuda",
    label="Ajuda",
    table="help_events",
    fields=FIELDS,
    clean=clean,
    pix_required=True,
    has_goal=True,
)
