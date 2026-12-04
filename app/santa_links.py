"""Signed photo links for Wishly lists linked to a secret Santa group.

The person who drew a participant has no session, so the photo of an item on the participant's
linked list is opened by a link that names the group, the item and a short hash of the photo
address, plus an HMAC of all three. A new photo, an unlinked list or a deleted group ends it.
The key is derived from JWT_SECRET with its own label, so it never opens an e-mail photo link.
"""

from __future__ import annotations

import hashlib
import hmac
from urllib.parse import urlencode

from .auth import jwt_secret
from .email_links import image_version

_PURPOSE = b"wishly-santa-image-v1"


def _signature(slug: str, item_id: str, version: str) -> str:
    key = hmac.new(jwt_secret().encode(), _PURPOSE, hashlib.sha256).digest()
    return hmac.new(key, f"{slug}|{item_id}|{version}".encode(), hashlib.sha256).hexdigest()[:32]


def santa_image_path(slug: str, item_id: str, image_url: str | None) -> str | None:
    """API path (no origin) of the photo, or None when the item has none."""
    if not image_url:
        return None
    version = image_version(image_url)
    query = urlencode({"v": version, "sig": _signature(slug, item_id, version)})
    return f"/api/secret-santa/{slug}/items/{item_id}/image?{query}"


def valid_santa_image(slug: str, item_id: str, image_url: str | None, version: str, signature: str) -> bool:
    if not image_url or not version or not signature:
        return False
    if not hmac.compare_digest(version, image_version(image_url)):
        return False
    return hmac.compare_digest(signature, _signature(slug, item_id, version))
