"""Validation and fixed rules for secret Santa groups. Errors are pt-BR `ValueError`s (400)."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

MAX_PARTICIPANTS = 100
MAX_NAME = 40
MAX_BUDGET_CENTS = 10_000_000
MAX_WISHES = 30
MAX_WISH_TITLE = 80
MAX_WISH_URL = 2000
# Retention: the group and every participant's data are deleted after these many days.
DAYS_AFTER_EVENT = 60
DAYS_WITHOUT_EVENT = 120

SLUG_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SLUG_LENGTH = 12


def _collapse(value: str | None) -> str:
    return " ".join((value or "").split())


def clean_group_name(value: str | None) -> str:
    name = _collapse(value)
    if not name:
        raise ValueError("Dê um nome ao amigo secreto.")
    if len(name) > MAX_NAME:
        raise ValueError(f"O nome do grupo pode ter no máximo {MAX_NAME} caracteres.")
    return name


def clean_participant_name(value: str | None) -> str:
    name = _collapse(value)
    if not name:
        raise ValueError("Informe o nome da pessoa.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Cada nome pode ter no máximo {MAX_NAME} caracteres.")
    return name


def name_key(name: str) -> str:
    """Two names that differ only in case or spacing are the same person."""
    return _collapse(name).casefold()


def clean_budget(low: int | None, high: int | None) -> tuple[int | None, int | None]:
    for value in (low, high):
        if value is not None and not 0 <= value <= MAX_BUDGET_CENTS:
            raise ValueError("Informe um valor entre R$ 0 e R$ 100.000.")
    if low is not None and high is not None and low > high:
        raise ValueError("O valor mínimo não pode ser maior que o máximo.")
    return low, high


def _now() -> datetime:
    return datetime.now(timezone.utc)


def clean_event_at(value: str | None, *, now: datetime | None = None) -> str | None:
    """An ISO date-time with a time zone, stored in UTC. From yesterday up to one year ahead."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Informe uma data válida.") from None
    if parsed.tzinfo is None:
        raise ValueError("Informe uma data válida.")
    moment = parsed.astimezone(timezone.utc)
    current = now or _now()
    if moment < current - timedelta(days=1):
        raise ValueError("A data do evento já passou.")
    if moment > current + timedelta(days=366):
        raise ValueError("Escolha uma data até um ano à frente.")
    return moment.isoformat(timespec="seconds")


def delete_after(event_at: str | None, created_at: str) -> str:
    if event_at:
        base = datetime.fromisoformat(event_at) + timedelta(days=DAYS_AFTER_EVENT)
    else:
        base = datetime.fromisoformat(created_at) + timedelta(days=DAYS_WITHOUT_EVENT)
    return base.astimezone(timezone.utc).isoformat(timespec="seconds")


def new_slug() -> str:
    return "".join(secrets.choice(SLUG_ALPHABET) for _ in range(SLUG_LENGTH))


def valid_slug(value: str) -> bool:
    return len(value) == SLUG_LENGTH and all(char in SLUG_ALPHABET for char in value)


def clean_wish_title(value: str | None) -> str:
    title = _collapse(value)
    if not title:
        raise ValueError("Diga o que você quer ganhar.")
    if len(title) > MAX_WISH_TITLE:
        raise ValueError(f"O item pode ter no máximo {MAX_WISH_TITLE} caracteres.")
    return title


def clean_wish_url(value: str | None) -> str | None:
    """Optional link, only http(s). It is never fetched: the person who drew you opens it."""
    raw = (value or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if (
        len(raw) > MAX_WISH_URL
        or parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or any(char.isspace() for char in raw)
    ):
        raise ValueError("Use um link que comece com http:// ou https://.")
    return raw


def clean_wish_price(value: int | None) -> int | None:
    if value is None:
        return None
    if not 0 <= value <= MAX_BUDGET_CENTS:
        raise ValueError("Informe um preço entre R$ 0 e R$ 100.000.")
    return value
