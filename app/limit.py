"""Small in-memory rate limiter for auth and store fetches."""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import time
from collections import defaultdict
from threading import Lock

from fastapi import HTTPException, Request

logger = logging.getLogger("uvicorn.error")


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        if self.limit <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            recent = [stamp for stamp in self._hits[key] if now - stamp < self.window_seconds]
            if len(recent) >= self.limit:
                self._hits[key] = recent
                return False
            recent.append(now)
            self._hits[key] = recent
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def _limit_from_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


class FailureLimiter:
    """Counts only failures per key, and blocks the key once it has too many inside the window.

    Used for sign-in by e-mail: a wrong password counts, a right one clears the count, so the owner
    of an account is not locked out by their own good logins. The key is the e-mail address whether
    or not an account exists, so the answer never tells the two apart.
    """

    def __init__(self, limit: int, window_seconds: float) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._lock = Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [stamp for stamp in self._hits[key] if now - stamp < self.window_seconds]
        self._hits[key] = recent
        return recent

    def blocked(self, key: str) -> bool:
        if self.limit <= 0:
            return False
        with self._lock:
            return len(self._recent(key, time.monotonic())) >= self.limit

    def record(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._recent(key, now).append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


auth_limiter = RateLimiter(_limit_from_env("WISHLY_AUTH_RATE", 20))
# Sign-in: 10 wrong passwords for one e-mail in 15 minutes pause that e-mail for the rest of the window.
login_failures = FailureLimiter(_limit_from_env("WISHLY_LOGIN_FAILURES", 10), 900)
# Confirming an e-mail or opening a reset link: the per-code try limit is in the database; this
# one only slows a script that sweeps many accounts from one address.
verify_limiter = RateLimiter(_limit_from_env("WISHLY_VERIFY_RATE", 30))
forgot_limiter = RateLimiter(_limit_from_env("WISHLY_FORGOT_RATE", 10))
# Password-reset e-mails per address: 5 an hour, silently, so the answer stays the same.
forgot_email_limiter = RateLimiter(_limit_from_env("WISHLY_FORGOT_EMAIL_RATE", 5), 3600.0)
scrape_limiter = RateLimiter(_limit_from_env("WISHLY_SCRAPE_RATE", 30))
account_limiter = RateLimiter(_limit_from_env("WISHLY_ACCOUNT_RATE", 10))
invite_limiter = RateLimiter(_limit_from_env("WISHLY_INVITE_RATE", 5))
# Secret Santa: creating groups, claiming or adding a name on a public link, and e-mails to participants.
santa_create_limiter = RateLimiter(_limit_from_env("WISHLY_SANTA_CREATE_RATE", 10))
santa_join_limiter = RateLimiter(_limit_from_env("WISHLY_SANTA_JOIN_RATE", 60))
santa_email_limiter = RateLimiter(_limit_from_env("WISHLY_SANTA_EMAIL_RATE", 5))
# Opening Stripe Checkout or the customer portal: each one is a call to Stripe.
billing_limiter = RateLimiter(_limit_from_env("WISHLY_BILLING_RATE", 10))
# Counting clicks on product links: generous, it only keeps a script from filling the table.
click_limiter = RateLimiter(_limit_from_env("WISHLY_CLICK_RATE", 60))
# Custom events: creating them, and answering, leaving a message or reserving on a public page.
event_create_limiter = RateLimiter(_limit_from_env("WISHLY_EVENT_CREATE_RATE", 10))
event_guest_limiter = RateLimiter(_limit_from_env("WISHLY_EVENT_GUEST_RATE", 30))


def _forwarded_client(request: Request) -> tuple[str | None, str]:
    """Visitor IP sent by the web BFF, accepted only with the shared secret.

    Behind Render every request arrives from the platform proxy, so `request.client.host` is the
    same for all visitors. The BFF (Vercel) knows the visitor's address and forwards it in
    `X-Wishly-Client-IP`, signed by `X-Wishly-Proxy-Secret`. Without `WISHLY_BFF_SECRET` set, or with a
    wrong secret, the header is ignored so a direct caller cannot pick its own rate-limit bucket.
    Returns (ip, reason); reason is `ok` or why the address was not trusted.
    """
    secret = (os.environ.get("WISHLY_BFF_SECRET") or "").strip()
    if len(secret) < 16:
        return None, "api-secret-missing-or-short"
    sent = request.headers.get("x-wishly-proxy-secret")
    if not sent:
        return None, "no-secret-header"
    if not hmac.compare_digest(sent.encode(), secret.encode()):
        return None, "secret-mismatch"
    try:
        return str(ipaddress.ip_address((request.headers.get("x-wishly-client-ip") or "").strip())), "ok"
    except ValueError:
        return None, "bad-or-missing-ip"


def _trusted_client_ip(request: Request) -> str | None:
    return _forwarded_client(request)[0]


def _client_key(request: Request, bucket: str) -> str:
    return f"{bucket}:{_client_id(request)[0]}"


def _client_id(request: Request) -> tuple[str, str]:
    """Return (address, source). Source is `bff` for a verified forwarded IP, else `proxy`."""
    forwarded = _trusted_client_ip(request)
    if forwarded:
        return forwarded, "bff"
    return (request.client.host if request.client else "unknown"), "proxy"


def _enforce(limiter: RateLimiter, request: Request, bucket: str, message: str) -> None:
    if limiter.allow(_client_key(request, bucket)):
        return
    address, source = _client_id(request)
    # Diagnostics for operators: `source=bff` proves the web secret matches on both sides.
    reason = _forwarded_client(request)[1]
    logger.warning("rate limit hit bucket=%s source=%s ip=%s reason=%s", bucket, source, address, reason)
    raise HTTPException(429, message)


def limit_auth(request: Request) -> None:
    _enforce(auth_limiter, request, "auth", "Muitas tentativas de entrar. Espere um minuto e tente de novo.")


def limit_verify(request: Request) -> None:
    _enforce(verify_limiter, request, "verify", "Muitas tentativas seguidas. Espere um minuto e tente de novo.")


def limit_forgot(request: Request) -> None:
    _enforce(forgot_limiter, request, "forgot", "Muitos pedidos seguidos. Espere um minuto e tente de novo.")


def limit_account(request: Request) -> None:
    _enforce(account_limiter, request, "account", "Muitas alterações na conta. Espere um minuto e tente de novo.")


def limit_scrape(request: Request) -> None:
    _enforce(scrape_limiter, request, "scrape", "Muitas leituras de loja seguidas. Espere um minuto e tente de novo.")


def limit_invite(request: Request) -> None:
    _enforce(invite_limiter, request, "invite", "Muitos convites por e-mail. Espere um minuto e tente de novo.")


def limit_santa_create(request: Request) -> None:
    _enforce(santa_create_limiter, request, "santa-create", "Muitos grupos seguidos. Espere um minuto e tente de novo.")


def limit_santa_join(request: Request) -> None:
    _enforce(santa_join_limiter, request, "santa-join", "Muitas tentativas seguidas. Espere um minuto e tente de novo.")


def limit_santa_email(request: Request) -> None:
    _enforce(santa_email_limiter, request, "santa-email", "Muitos e-mails seguidos. Espere um minuto e tente de novo.")


def limit_billing(request: Request) -> None:
    _enforce(billing_limiter, request, "billing", "Muitas tentativas seguidas. Espere um minuto e tente de novo.")


def limit_click(request: Request) -> None:
    _enforce(click_limiter, request, "click", "Muitos cliques seguidos. Espere um minuto e tente de novo.")


def limit_event_create(request: Request) -> None:
    _enforce(
        event_create_limiter, request, "event-create", "Muitos eventos seguidos. Espere um minuto e tente de novo."
    )


def limit_event_guest(request: Request) -> None:
    _enforce(
        event_guest_limiter, request, "event-guest", "Muitas tentativas seguidas. Espere um minuto e tente de novo."
    )
