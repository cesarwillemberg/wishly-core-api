"""One-time codes and links for confirming an e-mail and resetting a password.

A 6-digit code has only a million values, so it is never stored as a plain hash: the digest is an
HMAC bound to the code's own row id, with a key derived from `JWT_SECRET`. The brute-force limit
lives in the database (`email_codes.attempts`), not here. Reset links carry 256 random bits, so a
plain SHA-256 digest is enough, as for e-mail invites.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from .auth import jwt_secret

CODE_MINUTES = 15
CODE_MAX_ATTEMPTS = 5
RESEND_SECONDS = 60
RESENDS_PER_HOUR = 5
RESET_MINUTES = 60

_CODE_PURPOSE = b"wishly-email-code-v1"


def _key() -> bytes:
    return hmac.new(jwt_secret().encode(), _CODE_PURPOSE, hashlib.sha256).digest()


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def code_digest(code_id: str, code: str) -> str:
    return hmac.new(_key(), f"{code_id}|{code}".encode(), hashlib.sha256).hexdigest()


def code_matches(code_id: str, code: str, stored_digest: str) -> bool:
    return hmac.compare_digest(code_digest(code_id, code), stored_digest)


def clean_code(value: str | None) -> str | None:
    """The 6 digits, or None. Spaces and a dash are allowed because people paste "123 456"."""
    digits = "".join(char for char in (value or "") if char.isdigit())
    stripped = (value or "").replace(" ", "").replace("-", "")
    return digits if len(digits) == 6 and stripped == digits else None


def new_reset_token() -> str:
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def code_expiry() -> str:
    return _iso(datetime.now(timezone.utc) + timedelta(minutes=CODE_MINUTES))


def reset_expiry() -> str:
    return _iso(datetime.now(timezone.utc) + timedelta(minutes=RESET_MINUTES))


def hour_ago() -> str:
    return _iso(datetime.now(timezone.utc) - timedelta(hours=1))


def seconds_until_resend(newest_created_at: str | None) -> int:
    """How long the person still has to wait before another code may be sent."""
    if not newest_created_at:
        return 0
    created = datetime.fromisoformat(newest_created_at)
    elapsed = (datetime.now(timezone.utc) - created).total_seconds()
    return max(0, int(RESEND_SECONDS - elapsed + 0.999))
