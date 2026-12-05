"""Signed links that an e-mail opens without a session.

Photo links name the item, a short hash of the photo address it was made for (`v`) and an HMAC of
both (`sig`). They open only that photo of that item: a new photo or a deleted item ends them.

Unsubscribe links name the account (`u`) and carry an HMAC of it. They only turn price e-mails off.
Event summary links name one custom event (`e`) and only turn that event's daily summary off.

Each kind has its own key derived from JWT_SECRET, so no new variable is needed and one kind of
signature never opens the other.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from urllib.parse import urlencode

from .auth import jwt_secret

_IMAGE_PURPOSE = b"wishly-email-image-v1"
_UNSUBSCRIBE_PURPOSE = b"wishly-email-unsubscribe-v1"
_EVENT_DIGEST_PURPOSE = b"wishly-event-digest-unsubscribe-v1"


def _key(purpose: bytes) -> bytes:
    return hmac.new(jwt_secret().encode(), purpose, hashlib.sha256).digest()


def image_version(image_url: str) -> str:
    return hashlib.sha256(image_url.encode()).hexdigest()[:16]


def image_signature(item_id: str, version: str) -> str:
    return hmac.new(_key(_IMAGE_PURPOSE), f"{item_id}|{version}".encode(), hashlib.sha256).hexdigest()[:32]


def short_base() -> str | None:
    """The API's public origin. The daily price check has no request to take it from."""
    configured = (os.environ.get("PUBLIC_SHORT_BASE") or "").strip().rstrip("/")
    return configured or None


def email_image_url(item_id: str, image_url: str | None, *, base: str | None = None) -> str | None:
    origin = base or short_base()
    if not origin or not image_url:
        return None
    version = image_version(image_url)
    query = urlencode({"v": version, "sig": image_signature(item_id, version)})
    return f"{origin}/api/email/items/{item_id}/image?{query}"


def valid_image_link(item_id: str, image_url: str | None, version: str, signature: str) -> bool:
    if not image_url or not version or not signature:
        return False
    if not hmac.compare_digest(version, image_version(image_url)):
        return False
    return hmac.compare_digest(signature, image_signature(item_id, version))


def unsubscribe_signature(user_id: str) -> str:
    return hmac.new(_key(_UNSUBSCRIBE_PURPOSE), user_id.encode(), hashlib.sha256).hexdigest()[:32]


def unsubscribe_url(user_id: str, *, base: str | None = None) -> str | None:
    """One-click unsubscribe address (RFC 8058) on the API's public origin."""
    origin = base or short_base()
    if not origin:
        return None
    query = urlencode({"u": user_id, "sig": unsubscribe_signature(user_id)})
    return f"{origin}/api/email/unsubscribe?{query}"


def valid_unsubscribe_link(user_id: str, signature: str) -> bool:
    if not user_id or not signature:
        return False
    return hmac.compare_digest(signature.encode(), unsubscribe_signature(user_id).encode())


def event_digest_signature(event_id: str) -> str:
    return hmac.new(_key(_EVENT_DIGEST_PURPOSE), event_id.encode(), hashlib.sha256).hexdigest()[:32]


def event_digest_unsubscribe_url(event_id: str, *, base: str | None = None) -> str | None:
    """One-click address that turns off the daily summary of one custom event."""
    origin = base or short_base()
    if not origin:
        return None
    query = urlencode({"e": event_id, "sig": event_digest_signature(event_id)})
    return f"{origin}/api/email/event-digest/unsubscribe?{query}"


def valid_event_digest_link(event_id: str, signature: str) -> bool:
    if not event_id or not signature:
        return False
    return hmac.compare_digest(signature.encode(), event_digest_signature(event_id).encode())
