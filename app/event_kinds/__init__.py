"""The custom event kinds. Each one has a module with its label, its own fields and their rules.

A kind's fields live in its own table (`table`), keyed by the event id; "outro" has none. `clean`
receives only the fields the client sent plus the ones already stored, and returns every field of
the kind checked, so creating and editing go through the same rules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.rows import CustomKind

Details = dict[str, Any]


@dataclass(frozen=True)
class KindDef:
    kind: CustomKind
    label: str
    # The kind's own table, or None when it has no fields of its own.
    table: str | None
    fields: tuple[str, ...]
    clean: Callable[[Mapping[str, Any], Mapping[str, Any]], Details]
    # The page cannot be published without a Pix key (the money is the point of the event).
    pix_required: bool = False
    # Has `goal_cents` and `raised_cents`.
    has_goal: bool = False
    # The organizer names the kind (`events.custom_label`).
    needs_label: bool = False


def merged(sent: Mapping[str, Any], current: Mapping[str, Any], fields: tuple[str, ...]) -> Details:
    return {field: sent[field] if field in sent else current.get(field) for field in fields}


def _registry() -> dict[CustomKind, KindDef]:
    from app.event_kinds import baby_shower, birthday, donation, fundraiser, help, other

    kinds = (baby_shower.KIND, birthday.KIND, fundraiser.KIND, help.KIND, donation.KIND, other.KIND)
    return {kind.kind: kind for kind in kinds}


KINDS: dict[CustomKind, KindDef] = _registry()


def kind_of(value: str | None) -> KindDef | None:
    key = (value or "").strip()
    return next((kind for kind in KINDS.values() if kind.kind == key), None)
