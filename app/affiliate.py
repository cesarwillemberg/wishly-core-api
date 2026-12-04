"""Affiliate links: the address a click on an item opens, with the store's affiliate code.

The link the person saved never changes; `buy_url` is built each time an item is sent. A store
without a rule (or with its code unset) gets the saved link as it is. Only http(s) links are
returned; the `.invalid` placeholder of old items gets None.

Never put `buy_url` in an e-mail: the Amazon program forbids affiliate links in e-mails.

Rules (all optional, read from the environment):
- Amazon Brasil: `AFFILIATE_AMAZON_TAG` goes in `tag=` (an existing tag is replaced).
- Awin stores: `AFFILIATE_AWIN_ID` (the publisher id) and `AFFILIATE_AWIN_MERCHANTS`, a comma list
  of `domain:merchant_id` (e.g. `kabum.com.br:17729`). The link becomes Awin's deep link.
"""

from __future__ import annotations

import os
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from app.fetch import host_matches

AMAZON_DOMAINS = ("amazon.com.br",)
AWIN_DEEP_LINK = "https://www.awin1.com/cread.php"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _awin_merchants() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for entry in _env("AFFILIATE_AWIN_MERCHANTS").split(","):
        domain, _, merchant = entry.strip().partition(":")
        domain, merchant = domain.strip().lower(), merchant.strip()
        if domain and merchant.isdigit():
            found.append((domain, merchant))
    return found


def _with_query(url: str, key: str, value: str) -> str:
    parts = urlparse(url)
    query = [(name, current) for name, current in parse_qsl(parts.query, keep_blank_values=True) if name != key]
    query.append((key, value))
    return urlunparse(parts._replace(query=urlencode(query)))


def buy_url(url: str | None) -> str | None:
    """Where "buy" leads for a saved product link, or None when there is nothing to open."""
    raw = (url or "").strip()
    try:
        parts = urlparse(raw)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host or host.endswith(".invalid"):
        return None
    tag = _env("AFFILIATE_AMAZON_TAG")
    if tag and any(host_matches(host, domain) for domain in AMAZON_DOMAINS):
        return _with_query(raw, "tag", tag)
    publisher = _env("AFFILIATE_AWIN_ID")
    if publisher.isdigit():
        for domain, merchant in _awin_merchants():
            if host_matches(host, domain):
                return f"{AWIN_DEEP_LINK}?awinmid={merchant}&awinaffid={publisher}&ued={quote(raw, safe='')}"
    return raw
