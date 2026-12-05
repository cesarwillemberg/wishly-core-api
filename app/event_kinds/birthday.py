"""Aniversário: who has the birthday and, optionally, the age they turn."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import custom_event_rules as rules
from app.event_kinds import Details, KindDef, merged

FIELDS = ("person_name", "turning_age")
MAX_AGE = 130


def clean(sent: Mapping[str, Any], current: Mapping[str, Any]) -> Details:
    values = merged(sent, current, FIELDS)
    age = values["turning_age"]
    if age is not None and (not isinstance(age, int) or isinstance(age, bool) or not 0 <= age <= MAX_AGE):
        raise ValueError(f"Informe uma idade entre 0 e {MAX_AGE}.")
    return {
        "person_name": rules.required_line(
            values["person_name"], rules.MAX_GUEST_NAME, "O nome do aniversariante", "Informe quem faz aniversário."
        ),
        "turning_age": age,
    }


KIND = KindDef(kind="aniversario", label="Aniversário", table="birthday_events", fields=FIELDS, clean=clean)
