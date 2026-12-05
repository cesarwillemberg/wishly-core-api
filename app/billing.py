"""Stripe, and nothing else: the few REST calls the plans need and the webhook signature check.

Calls go through httpx (already a dependency) with the API version pinned, so the request and
answer shapes do not change when the Stripe account's default version moves. Pix Automático
(`payment_method_options.pix.mandate_options`) needs 2026-04-22.dahlia or later, and is only sent
with `STRIPE_PIX_AUTOMATICO=1`: Brazilian Stripe accounts do not offer it.

Tests replace `request` (or the functions built on it); nothing here touches the database.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any, Literal

import httpx

logger = logging.getLogger("wishly.billing")

STRIPE_API = "https://api.stripe.com/v1"
API_VERSION = "2026-04-22.dahlia"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
# A webhook older than this is refused, so a captured one cannot be replayed later.
SIGNATURE_TOLERANCE = 300

PlusKind = Literal["plus_monthly", "plus_yearly"]
PLUS_KINDS: dict[str, PlusKind] = {"plus_monthly": "plus_monthly", "plus_yearly": "plus_yearly"}
# One-off passes, and what each one frees.
PASS_KINDS: dict[str, Literal["list", "santa", "event"]] = {
    "pass_list": "list",
    "pass_santa": "santa",
    "pass_event": "event",
}
_PRICE_ENV: dict[str, str] = {
    "plus_monthly": "STRIPE_PRICE_PLUS_MONTHLY",
    "plus_yearly": "STRIPE_PRICE_PLUS_YEARLY",
    "pass_list": "STRIPE_PRICE_PASS_LIST",
    "pass_santa": "STRIPE_PRICE_PASS_SANTA",
    "pass_event": "STRIPE_PRICE_PASS_EVENT",
}
_PIX_SCHEDULE: dict[str, str] = {"plus_monthly": "monthly", "plus_yearly": "yearly"}
# How a Checkout session may be paid. A missing method means card.
PaymentMethod = Literal["card", "pix"]
PAYMENT_METHODS: dict[str, PaymentMethod] = {"card": "card", "pix": "pix"}
# A Pix code expires after one hour (Stripe allows 10 s to 14 days; its default is one day).
PIX_EXPIRES_SECONDS = 3600
# The range Stripe accepts for `subscription_data[trial_end]`: at least 48 hours ahead (one more
# hour of margin) and at most two years.
TRIAL_MIN = timedelta(hours=49)
TRIAL_MAX = timedelta(days=730)

JsonObject = dict[str, Any]


class StripeError(Exception):
    """Stripe refused or could not be reached. `message` is Stripe's, for the logs only."""

    def __init__(
        self,
        status: int,
        message: str,
        code: str | None = None,
        *,
        error_type: str | None = None,
        param: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.error_type = error_type
        self.param = param


_PIX_REFUSAL_CODES = frozenset({"payment_method_unactivated", "payment_method_unsupported_type"})


def pix_refused(exc: StripeError) -> bool:
    """Whether Stripe refused a Pix-only session because the account cannot take Pix there.

    A 400 `invalid_request_error` on `payment_method_types`, or with a code saying the method is
    not activated or not supported. The shape is assumed from Stripe's error codes and was not yet
    seen against a real account. Callers ask only for Pix sessions; a card refusal is never this.
    """
    if exc.status != 400 or exc.error_type != "invalid_request_error":
        return False
    return (exc.param or "").startswith("payment_method_types") or exc.code in _PIX_REFUSAL_CODES


class InvalidSignature(Exception):
    pass


def secret_key() -> str:
    return (os.environ.get("STRIPE_SECRET_KEY") or "").strip()


def webhook_secret() -> str:
    return (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()


def configured() -> bool:
    return bool(secret_key())


def price_id(kind: str) -> str | None:
    name = _PRICE_ENV.get(kind)
    value = (os.environ.get(name) or "").strip() if name else ""
    return value or None


def pix_automatico() -> bool:
    """Whether subscriptions offer Pix Automático. Off by default: Stripe accounts based in Brazil
    take Pix only for one-off payments (support.stripe.com, "How to enable Pix as a payment method
    in Brazil?"). One-off payments take the method the person chose (see `create_payment_checkout`)."""
    return (os.environ.get("STRIPE_PIX_AUTOMATICO") or "").strip() == "1"


def pix_schedule(kind: str) -> str:
    return _PIX_SCHEDULE.get(kind, "monthly")


def encode(params: Mapping[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's form encoding: nested keys in brackets, lists by index, booleans as true/false."""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        pairs.extend(_encode_value(name, value))
    return pairs


def _encode_value(name: str, value: Any) -> list[tuple[str, str]]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return encode(value, name)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        pairs: list[tuple[str, str]] = []
        for index, entry in enumerate(value):
            pairs.extend(_encode_value(f"{name}[{index}]", entry))
        return pairs
    if isinstance(value, bool):
        return [(name, "true" if value else "false")]
    return [(name, str(value))]


def _text(value: object) -> str | None:
    """A field of Stripe's error, kept only when it is a string."""
    return value if isinstance(value, str) else None


# Tests set this to an httpx.MockTransport.
transport: httpx.BaseTransport | None = None


def request(
    method: str, path: str, params: Mapping[str, Any] | None = None, *, idempotency_key: str | None = None
) -> JsonObject:
    key = secret_key()
    if not key:
        raise StripeError(0, "STRIPE_SECRET_KEY is not set")
    headers = {"Authorization": f"Bearer {key}", "Stripe-Version": API_VERSION}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    pairs = encode(params or {})
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
            if method == "GET":
                query: list[tuple[str, str | float | None]] = list(pairs)
                response = client.get(f"{STRIPE_API}{path}", params=query, headers=headers)
            else:
                response = client.request(method, f"{STRIPE_API}{path}", data=dict(pairs), headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("stripe %s %s failed: %s", method, path, type(exc).__name__)
        raise StripeError(0, type(exc).__name__) from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code >= 400:
        error = data.get("error") if isinstance(data, dict) else None
        error = error if isinstance(error, dict) else {}
        error_type, code, param = (_text(error.get(field)) for field in ("type", "code", "param"))
        # Only the type, code and param (a field name) reach the logs; the message can repeat what was sent.
        logger.warning(
            "stripe %s %s refused: status=%s type=%s code=%s param=%s",
            method,
            path,
            response.status_code,
            error_type,
            code,
            param,
        )
        raise StripeError(
            response.status_code, str(error.get("message") or ""), code, error_type=error_type, param=param
        )
    return data if isinstance(data, dict) else {}


# --- Prices ---

_PRICE_TTL = 3600.0
_price_cache: dict[str, tuple[float, JsonObject]] = {}
_price_lock = threading.Lock()


def get_price(price: str) -> JsonObject:
    """A Stripe price, kept for an hour: the plans page reads it on every visit."""
    now = time.monotonic()
    with _price_lock:
        hit = _price_cache.get(price)
        if hit is not None and now - hit[0] < _PRICE_TTL:
            return hit[1]
    found = request("GET", f"/prices/{price}")
    with _price_lock:
        _price_cache[price] = (time.monotonic(), found)
    return found


def clear_price_cache() -> None:
    with _price_lock:
        _price_cache.clear()


# --- Customers, Checkout and the portal ---


def create_customer(email: str, user_id: str) -> str:
    found = request(
        "POST",
        "/customers",
        {"email": email, "metadata": {"user_id": user_id}},
        idempotency_key=f"customer/{user_id}",
    )
    customer = found.get("id")
    if not isinstance(customer, str):
        raise StripeError(502, "customer without id")
    return customer


def create_subscription_checkout(
    *,
    customer: str,
    kind: str,
    price: str,
    amount_cents: int,
    user_id: str,
    success_url: str,
    cancel_url: str,
    trial_end: int | None = None,
) -> JsonObject:
    """A hosted Checkout page for Wishly Plus, by card, and by Pix Automático where the account has it.

    `trial_end` (Unix seconds) delays the first charge until a paid Pix year ends; without it the
    body is the same as before Pix years existed.
    """
    automatico = pix_automatico()
    subscription_data: JsonObject = {"metadata": {"user_id": user_id, "kind": kind}}
    if trial_end is not None:
        subscription_data["trial_end"] = trial_end
    return request(
        "POST",
        "/checkout/sessions",
        {
            "mode": "subscription",
            "customer": customer,
            "client_reference_id": user_id,
            "line_items": [{"price": price, "quantity": 1}],
            "payment_method_types": ["card", "pix"] if automatico else ["card"],
            "payment_method_options": (
                {
                    "pix": {
                        "mandate_options": {
                            "amount": amount_cents,
                            "amount_type": "maximum",
                            "currency": "brl",
                            "payment_schedule": pix_schedule(kind),
                            "reference": "Wishly Plus",
                        }
                    }
                }
                if automatico
                else None
            ),
            "metadata": {"user_id": user_id, "kind": kind},
            "subscription_data": subscription_data,
            "locale": "pt-BR",
            "success_url": success_url,
            "cancel_url": cancel_url,
        },
    )


def pix_year_line_item(price: Mapping[str, Any]) -> JsonObject:
    """The Checkout line for one Plus year paid by Pix: the yearly price's amount, currency and
    product as `price_data`, because a recurring price cannot be sold in `mode=payment`.

    Raises `StripeError` (502) when the price names no product, so the route answers `STRIPE_DOWN`.
    """
    product = price.get("product")
    if not isinstance(product, str) or not product:
        logger.warning("stripe price plus_yearly has no product")
        raise StripeError(502, "price without product")
    currency = price.get("currency")
    return {
        "price_data": {
            "currency": currency if isinstance(currency, str) and currency else "brl",
            "unit_amount": price.get("unit_amount"),
            "product": product,
        },
        "quantity": 1,
    }


def create_payment_checkout(
    *,
    customer: str,
    kind: str,
    method: PaymentMethod,
    line_item: JsonObject,
    user_id: str,
    target_id: str | None,
    success_url: str,
    cancel_url: str,
) -> JsonObject:
    """A hosted Checkout page paid once, by the one method the person chose.

    Only that method is listed, so an account without Pix still opens card sessions; a Pix code
    expires after `PIX_EXPIRES_SECONDS`. `line_item` is the whole Checkout line (a price id and
    quantity for a pass, `pix_year_line_item` for a Plus year by Pix). A pass carries `target_id`
    in its metadata; without one (a Plus year) the key is left out.
    """
    metadata = {"user_id": user_id, "kind": kind, "target_id": target_id}
    return request(
        "POST",
        "/checkout/sessions",
        {
            "mode": "payment",
            "customer": customer,
            "client_reference_id": user_id,
            "line_items": [line_item],
            "payment_method_types": [method],
            "payment_method_options": (
                {"pix": {"expires_after_seconds": PIX_EXPIRES_SECONDS}} if method == "pix" else None
            ),
            "metadata": metadata,
            "payment_intent_data": {"metadata": metadata},
            "locale": "pt-BR",
            "success_url": success_url,
            "cancel_url": cancel_url,
        },
    )


def create_portal(customer: str, return_url: str) -> str:
    found = request("POST", "/billing_portal/sessions", {"customer": customer, "return_url": return_url})
    url = found.get("url")
    if not isinstance(url, str):
        raise StripeError(502, "portal without url")
    return url


def get_checkout_session(session_id: str) -> JsonObject:
    # The intent tells a refused or abandoned Pix apart from one still waiting to be paid.
    return request("GET", f"/checkout/sessions/{session_id}", {"expand": ["payment_intent"]})


def get_subscription(subscription_id: str) -> JsonObject:
    return request("GET", f"/subscriptions/{subscription_id}")


def customer_subscriptions(customer: str) -> list[JsonObject]:
    found = request("GET", "/subscriptions", {"customer": customer, "status": "all", "limit": 10})
    data = found.get("data")
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


# --- What a subscription grants ---


def _number(value: Any) -> int | None:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def subscription_period(subscription: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """(start, end) of the current period as Unix seconds.

    Since API version 2025-03-31 the period lives on each subscription item; older answers and
    webhook payloads still carry it on the subscription.
    """
    start = _number(subscription.get("current_period_start"))
    end = _number(subscription.get("current_period_end"))
    items = subscription.get("items")
    data = items.get("data") if isinstance(items, Mapping) else None
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, Mapping):
                continue
            start = start if start is not None else _number(item.get("current_period_start"))
            end = max(end or 0, _number(item.get("current_period_end")) or 0) or end
    return start, end


# --- Webhooks ---


def verify_webhook(payload: bytes, header: str | None, secret: str, *, now: float | None = None) -> None:
    """Checks the `Stripe-Signature` header: HMAC-SHA256 of "t.payload" with the endpoint secret."""
    if not secret or not header:
        raise InvalidSignature("missing")
    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            try:
                timestamp = int(value)
            except ValueError:
                raise InvalidSignature("bad timestamp") from None
        elif name == "v1" and value:
            signatures.append(value)
    if timestamp is None or not signatures:
        raise InvalidSignature("incomplete")
    if abs((now if now is not None else time.time()) - timestamp) > SIGNATURE_TOLERANCE:
        raise InvalidSignature("too old")
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise InvalidSignature("mismatch")


def sign_webhook(payload: bytes, secret: str, timestamp: int) -> str:
    """The header Stripe would send. Used by the tests and by the optional web relay."""
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"
