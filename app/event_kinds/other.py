"""Outro: the organizer names the kind (`events.custom_label`). No fields of its own, so no table."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.event_kinds import Details, KindDef


def clean(_sent: Mapping[str, Any], _current: Mapping[str, Any]) -> Details:
    return {}


KIND = KindDef(kind="outro", label="Outro", table=None, fields=(), clean=clean, needs_label=True)
