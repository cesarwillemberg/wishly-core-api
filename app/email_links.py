"""Signed links that let an e-mail show one item's photo without a session.

A link names the item, a short hash of the photo address it was made for (`v`) and an HMAC of
both (`sig`). It opens only that photo of that item: a new photo or a deleted item ends it.
The key is derived from JWT_SECRET, so no new variable is needed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from urllib.parse import urlencode

from .auth import jwt_secret

_PURPOSE = b"wishly-email-image-v1"


def _key() -> bytes:
    return hmac.new(jwt_secret().encode(), _PURPOSE, hashlib.sha256).digest()


def image_version(image_url: str) -> str:
    return hashlib.sha256(image_url.encode()).hexdigest()[:16]


def image_signature(item_id: str, version: str) -> str:
    return hmac.new(_key(), f"{item_id}|{version}".encode(), hashlib.sha256).hexdigest()[:32]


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
