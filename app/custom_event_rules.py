"""Validation and fixed rules shared by the custom event kinds. Errors are pt-BR `ValueError`s (400).

Each kind's own fields are checked in `app/event_kinds/`. What is here applies to all of them: the
title, the date, the place and the text, the Pix key, money, guests and how long an event is kept.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.rows import GuestAnswer
from app.santa_rules import new_slug, valid_slug

__all__ = ["new_slug", "valid_slug"]

MAX_TITLE = 80
MAX_LABEL = 40
MAX_LOCATION = 160
MAX_DESCRIPTION = 2000
MAX_GUEST_NAME = 60
MAX_MESSAGE = 500
MAX_GUESTS = 500
MAX_DRAFTS = 10
# R$ 1.000.000,00
MAX_CENTS = 100_000_000
# The static Pix QR code (BR Code) carries the receiver's name and city, with these limits.
MAX_PIX_NAME = 25
MAX_PIX_CITY = 15
MAX_PIX_KEY = 77
# How far ahead a date may be.
MAX_DAYS_AHEAD = 731

# Retention. A draft never published goes after `DRAFT_DAYS`; a published event `DAYS_AFTER_EVENT`
# after its date, or `DAYS_WITHOUT_EVENT` after it was published when it has none.
DRAFT_DAYS = 30
DAYS_AFTER_EVENT = 180
DAYS_WITHOUT_EVENT = 365

ANSWERS: dict[str, GuestAnswer] = {"going": "going", "maybe": "maybe", "not_going": "not_going"}

PixKeyType = Literal["cpf", "cnpj", "email", "phone", "random"]


def collapse(value: str | None) -> str:
    return " ".join((value or "").split())


def name_key(name: str) -> str:
    """Two names that differ only in case or spacing are the same person."""
    return collapse(name).casefold()


def clean_title(value: str | None) -> str:
    title = collapse(value)
    if not title:
        raise ValueError("Dê um nome ao evento.")
    if len(title) > MAX_TITLE:
        raise ValueError(f"O nome do evento pode ter no máximo {MAX_TITLE} caracteres.")
    return title


def clean_custom_label(value: str | None) -> str:
    label = collapse(value)
    if not label:
        raise ValueError("Diga que tipo de evento é este.")
    if len(label) > MAX_LABEL:
        raise ValueError(f"O tipo do evento pode ter no máximo {MAX_LABEL} caracteres.")
    return label


def clean_line(value: str | None, limit: int, what: str) -> str | None:
    """One optional line of text. Empty is None."""
    text = collapse(value)
    if not text:
        return None
    if len(text) > limit:
        raise ValueError(f"{what} pode ter no máximo {limit} caracteres.")
    return text


def required_line(value: str | None, limit: int, what: str, missing: str) -> str:
    text = clean_line(value, limit, what)
    if text is None:
        raise ValueError(missing)
    return text


def clean_text(value: str | None, limit: int, what: str) -> str | None:
    """Optional text that keeps its line breaks (at most two in a row). Empty is None."""
    lines = [" ".join(line.split()) for line in (value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not text:
        return None
    if len(text) > limit:
        raise ValueError(f"{what} pode ter no máximo {limit} caracteres.")
    return text


def _now() -> datetime:
    return datetime.now(timezone.utc)


def clean_starts_at(value: str | None, *, now: datetime | None = None) -> str | None:
    """An ISO date-time with a time zone, stored in UTC. From yesterday up to two years ahead."""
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
    if moment > current + timedelta(days=MAX_DAYS_AHEAD):
        raise ValueError("Escolha uma data até dois anos à frente.")
    return moment.isoformat(timespec="seconds")


def delete_after(*, published: bool, starts_at: str | None, created_at: str, published_at: str | None) -> str:
    if not published:
        base = datetime.fromisoformat(created_at) + timedelta(days=DRAFT_DAYS)
    elif starts_at:
        base = datetime.fromisoformat(starts_at) + timedelta(days=DAYS_AFTER_EVENT)
    else:
        base = datetime.fromisoformat(published_at or created_at) + timedelta(days=DAYS_WITHOUT_EVENT)
    return base.astimezone(timezone.utc).isoformat(timespec="seconds")


def clean_cents(value: int | None, what: str, *, required: bool = False, allow_zero: bool = False) -> int | None:
    if value is None:
        if required:
            raise ValueError(f"Informe {what}.")
        return None
    low = 0 if allow_zero else 1
    if not low <= value <= MAX_CENTS:
        raise ValueError(f"Informe {what} entre R$ {low} e R$ 1.000.000.")
    return value


# --- Pix ---

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_RANDOM = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _cpf_ok(digits: str) -> bool:
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    for size in (9, 10):
        total = sum(int(digits[i]) * (size + 1 - i) for i in range(size))
        check = (total * 10) % 11 % 10
        if check != int(digits[size]):
            return False
    return True


def _cnpj_ok(digits: str) -> bool:
    if len(digits) != 14 or digits == digits[0] * 14:
        return False
    for size in (12, 13):
        weights = [*range(size - 7, 1, -1), *range(9, 1, -1)]
        total = sum(int(digits[i]) * weights[i] for i in range(size))
        check = 11 - total % 11
        if (0 if check >= 10 else check) != int(digits[size]):
            return False
    return True


_INVALID_KEY = "Confira a chave Pix: use CPF, CNPJ, e-mail, celular com DDD ou a chave aleatória."


def pix_key_type(key: str) -> PixKeyType:
    """The type of a key already cleaned by `clean_pix_key`."""
    if key.startswith("+"):
        return "phone"
    if "@" in key:
        return "email"
    if _RANDOM.fullmatch(key):
        return "random"
    return "cnpj" if len(key) == 14 else "cpf"


def clean_pix_key(value: str | None) -> str | None:
    """A Pix key in the form the BR Code uses: CPF/CNPJ digits, +55 phone, lower-case e-mail or random key."""
    raw = (value or "").strip()
    if not raw:
        return None
    if len(raw) > MAX_PIX_KEY:
        raise ValueError(_INVALID_KEY)
    lowered = raw.lower()
    if "@" in raw:
        if not _EMAIL.fullmatch(lowered):
            raise ValueError(_INVALID_KEY)
        return lowered
    if _RANDOM.fullmatch(lowered):
        return lowered
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        if digits.startswith("55") and len(digits) in (12, 13):
            return f"+{digits}"
        raise ValueError(_INVALID_KEY)
    if not re.fullmatch(r"[\d\s().\-/]+", raw):
        raise ValueError(_INVALID_KEY)
    if len(digits) == 11 and _cpf_ok(digits):
        return digits
    if len(digits) == 14 and _cnpj_ok(digits):
        return digits
    if len(digits) in (10, 11):
        return f"+55{digits}"
    raise ValueError(_INVALID_KEY)


def clean_pix_name(value: str | None) -> str:
    name = collapse(value)
    if not name:
        raise ValueError("Informe o nome de quem recebe o Pix.")
    if len(name) > MAX_PIX_NAME:
        raise ValueError(f"O nome de quem recebe pode ter no máximo {MAX_PIX_NAME} caracteres.")
    return name


def clean_pix_city(value: str | None) -> str:
    city = collapse(value)
    if not city:
        raise ValueError("Informe a cidade de quem recebe o Pix.")
    if len(city) > MAX_PIX_CITY:
        raise ValueError(f"A cidade pode ter no máximo {MAX_PIX_CITY} caracteres.")
    return city


# --- Guests ---


def clean_guest_name(value: str | None) -> str:
    name = collapse(value)
    if not name:
        raise ValueError("Informe o seu nome.")
    if len(name) > MAX_GUEST_NAME:
        raise ValueError(f"O nome pode ter no máximo {MAX_GUEST_NAME} caracteres.")
    return name


def clean_answer(value: str | None) -> GuestAnswer:
    found = ANSWERS.get((value or "").strip())
    if found is None:
        raise ValueError("Escolha Vou, Talvez ou Não vou.")
    return found


def clean_message(value: str | None) -> str | None:
    return clean_text(value, MAX_MESSAGE, "O recado")
