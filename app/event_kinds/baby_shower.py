"""Chá de bebê: the baby's name and whether it is a boy, a girl or a surprise. Both optional."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import custom_event_rules as rules
from app.event_kinds import Details, KindDef, merged

FIELDS = ("baby_name", "baby_sex")
SEXES = frozenset({"menino", "menina", "surpresa"})


def clean(sent: Mapping[str, Any], current: Mapping[str, Any]) -> Details:
    values = merged(sent, current, FIELDS)
    sex = (values["baby_sex"] or "").strip().lower() or None
    if sex is not None and sex not in SEXES:
        raise ValueError("Escolha Menino, Menina ou Surpresa.")
    return {
        "baby_name": rules.clean_line(values["baby_name"], rules.MAX_GUEST_NAME, "O nome do bebê"),
        "baby_sex": sex,
    }


KIND = KindDef(kind="cha_de_bebe", label="Chá de bebê", table="baby_shower_events", fields=FIELDS, clean=clean)
