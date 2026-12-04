"""Wishly Plus through Stripe: the offers, the hosted Checkout page and the customer portal.

Payment happens on Stripe's own pages; the site only sends the person there and back. Without
`STRIPE_SECRET_KEY` these routes answer 404 (and the offers say nothing is for sale), so the API can
ship before payments are switched on. Like `account_routes.py`, the models are published.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from app import billing, billing_db, db, plans
from app.account_routes import web_base
from app.auth import current_user
from app.limit import limit_billing
from app.plan_routes import PlanResponse, plan_payload
from app.rows import User

JsonObject = dict[str, Any]
router = APIRouter()
logger = logging.getLogger("wishly.billing")

UNAVAILABLE = "O pagamento ainda não está disponível."
STRIPE_DOWN = "Não foi possível abrir o pagamento agora. Tente de novo em instantes."
ALREADY_PLUS = "Você já tem o Wishly Plus. Gerencie a assinatura nas configurações."


class Offer(BaseModel):
    kind: str
    price_cents: int
    currency: str
    interval: str | None


class OffersResponse(BaseModel):
    available: bool
    offers: list[Offer]


class CheckoutBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: str | None = None


class BillingRedirect(BaseModel):
    url: str


def require_configured() -> None:
    if not billing.configured():
        raise HTTPException(404, UNAVAILABLE)


def _price(kind: str) -> tuple[str, JsonObject]:
    price = billing.price_id(kind)
    if price is None:
        raise HTTPException(404, UNAVAILABLE)
    try:
        found = billing.get_price(price)
    except billing.StripeError as exc:
        raise HTTPException(502, STRIPE_DOWN) from exc
    if not isinstance(found.get("unit_amount"), int):
        logger.warning("stripe price %s has no unit_amount", kind)
        raise HTTPException(502, STRIPE_DOWN)
    return price, found


def has_live_subscription(user: User) -> bool:
    return plans.is_plus(user) and user["plus_status"] in plans.ACTIVE_STATUSES | {"past_due"}


def customer_for(user: User) -> str:
    """The account's Stripe customer, made on the first purchase and kept even if Checkout fails."""
    if user["stripe_customer_id"]:
        return user["stripe_customer_id"]
    try:
        customer = billing.create_customer(user["email"], user["id"])
    except billing.StripeError as exc:
        raise HTTPException(502, STRIPE_DOWN) from exc
    billing_db.set_customer(user["id"], customer)
    db.commit_request()
    stored = db.get_user(user["id"])
    return (stored or user)["stripe_customer_id"] or customer


@router.get("/api/billing/offers", response_model=OffersResponse)
def offers(_user: User = Depends(current_user)) -> JsonObject:
    if not billing.configured():
        return {"available": False, "offers": []}
    found: list[JsonObject] = []
    for kind in billing.PLUS_KINDS:
        price = billing.price_id(kind)
        if price is None:
            continue
        try:
            data = billing.get_price(price)
        except billing.StripeError:
            continue
        amount = data.get("unit_amount")
        if not isinstance(amount, int):
            continue
        recurring = data.get("recurring")
        interval = recurring.get("interval") if isinstance(recurring, dict) else None
        found.append(
            {
                "kind": kind,
                "price_cents": amount,
                "currency": str(data.get("currency") or "brl"),
                "interval": interval if isinstance(interval, str) else None,
            }
        )
    return {"available": bool(found), "offers": found}


@router.post("/api/billing/checkout", response_model=BillingRedirect)
def checkout(body: CheckoutBody, user: User = Depends(current_user), _: None = Depends(limit_billing)) -> JsonObject:
    require_configured()
    kind = billing.PLUS_KINDS.get((body.kind or "").strip())
    if kind is None:
        raise HTTPException(400, "Escolha o plano mensal ou o anual.")
    if has_live_subscription(user):
        raise HTTPException(409, ALREADY_PLUS)
    price, data = _price(kind)
    customer = customer_for(user)
    web = web_base()
    try:
        session = billing.create_subscription_checkout(
            customer=customer,
            kind=kind,
            price=price,
            amount_cents=int(data["unit_amount"]),
            user_id=user["id"],
            success_url=f"{web}/plano/obrigado?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{web}/plano",
        )
    except billing.StripeError as exc:
        raise HTTPException(502, STRIPE_DOWN) from exc
    url = session.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise HTTPException(502, STRIPE_DOWN)
    return {"url": url}


def _id(value: Any) -> str | None:
    """A Stripe reference: the id itself, or an expanded object carrying it."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict) and isinstance(value.get("id"), str):
        return value["id"]
    return None


def _moment(seconds: int | None) -> datetime | None:
    return datetime.fromtimestamp(seconds, tz=timezone.utc) if seconds is not None else None


def _metadata_user(source: dict[str, Any]) -> str | None:
    metadata = source.get("metadata")
    user_id = metadata.get("user_id") if isinstance(metadata, dict) else None
    return user_id if isinstance(user_id, str) and user_id else None


def sync_subscription(subscription_id: str) -> User | None:
    """Reads the subscription from Stripe and stores what it grants now.

    Every event leads here and asks Stripe for the current state, so events that arrive late or out
    of order cannot bring back an old state.
    """
    subscription = billing.get_subscription(subscription_id)
    customer = _id(subscription.get("customer"))
    user = billing_db.user_by_customer(customer) if customer else None
    if user is None:
        user_id = _metadata_user(subscription)
        user = db.get_user(user_id) if user_id else None
        if user is None:
            logger.warning("stripe subscription without a Wishly account")
            return None
        if customer:
            billing_db.set_customer(user["id"], customer)
    status = subscription.get("status")
    status = status if isinstance(status, str) else None
    start, end = billing.subscription_period(subscription)
    until = plans.plus_until_for(status, _moment(start), _moment(end))
    stored = user["stripe_subscription_id"]
    if stored and stored != subscription_id and until is None and plans.is_plus(user):
        # An old subscription ending must not end the one that replaced it.
        return user
    return billing_db.save_subscription(user["id"], subscription_id, status, until)


def _invoice_subscription(invoice: dict[str, Any]) -> str | None:
    found = _id(invoice.get("subscription"))
    if found:
        return found
    # Since API version 2025-03-31 the invoice names its subscription under `parent`.
    parent = invoice.get("parent")
    details = parent.get("subscription_details") if isinstance(parent, dict) else None
    return _id(details.get("subscription")) if isinstance(details, dict) else None


SUBSCRIPTION_EVENTS = frozenset(
    {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "customer.subscription.paused",
        "customer.subscription.resumed",
    }
)
INVOICE_EVENTS = frozenset({"invoice.paid", "invoice.payment_failed", "invoice.payment_succeeded"})


def apply_event(event: dict[str, Any]) -> None:
    kind = event.get("type")
    data = event.get("data")
    source = data.get("object") if isinstance(data, dict) else None
    if not isinstance(source, dict):
        return
    if kind == "checkout.session.completed":
        apply_checkout(source)
    elif kind in SUBSCRIPTION_EVENTS:
        subscription = _id(source.get("id"))
        if subscription:
            sync_subscription(subscription)
    elif kind in INVOICE_EVENTS:
        subscription = _invoice_subscription(source)
        if subscription:
            sync_subscription(subscription)
    elif kind == "mandate.updated":
        # A Pix Automático authorization revoked in the bank app. The next renewal then fails and
        # its invoice event ends Plus; nothing to change before that.
        logger.info("stripe mandate updated status=%s", source.get("status"))


def apply_checkout(session: dict[str, Any]) -> User | None:
    user_id = session.get("client_reference_id") or _metadata_user(session)
    customer = _id(session.get("customer"))
    if isinstance(user_id, str) and customer:
        billing_db.set_customer(user_id, customer)
    subscription = _id(session.get("subscription"))
    if session.get("mode") == "subscription" and subscription:
        return sync_subscription(subscription)
    return None


@router.post("/api/billing/webhook", include_in_schema=False)
async def webhook(request: Request) -> JsonObject:
    """Stripe's events. Answers 2xx only once an event was applied, so Stripe retries the rest."""
    secret = billing.webhook_secret()
    if not billing.configured() or not secret:
        raise HTTPException(404, "Não encontrado.")
    payload = await request.body()
    try:
        billing.verify_webhook(payload, request.headers.get("stripe-signature"), secret)
    except billing.InvalidSignature as exc:
        raise HTTPException(400, "Assinatura inválida.") from exc
    try:
        event = json.loads(payload)
    except ValueError as exc:
        raise HTTPException(400, "Evento inválido.") from exc
    if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not isinstance(event.get("type"), str):
        raise HTTPException(400, "Evento inválido.")
    return await run_in_threadpool(_handle_event, event)


def _handle_event(event: dict[str, Any]) -> JsonObject:
    if not billing_db.claim_event(event["id"], event["type"]):
        return {"received": True, "duplicate": True}
    try:
        apply_event(event)
    except billing.StripeError as exc:
        # The claim rolls back with this 503, so Stripe's retry is applied.
        raise HTTPException(503, "Stripe indisponível.") from exc
    logger.info("stripe event applied type=%s", event["type"])
    return {"received": True}


class SyncBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    session_id: str | None = None


class SyncResponse(BaseModel):
    # True while the payment has not confirmed yet (a Pix can take a moment).
    pending: bool
    plan: PlanResponse


@router.post("/api/billing/sync", response_model=SyncResponse)
def sync(body: SyncBody, user: User = Depends(current_user), _: None = Depends(limit_billing)) -> JsonObject:
    """Back from Checkout: asks Stripe directly, in case the webhook is late or was blocked."""
    require_configured()
    session_id = (body.session_id or "").strip()
    if not session_id.startswith("cs_") or len(session_id) > 255:
        raise HTTPException(404, "Pagamento não encontrado.")
    try:
        session = billing.get_checkout_session(session_id)
    except billing.StripeError as exc:
        if exc.status == 404:
            raise HTTPException(404, "Pagamento não encontrado.") from exc
        raise HTTPException(502, STRIPE_DOWN) from exc
    owner = session.get("client_reference_id") or _metadata_user(session)
    if owner != user["id"]:
        raise HTTPException(404, "Pagamento não encontrado.")
    try:
        apply_checkout(session)
    except billing.StripeError as exc:
        raise HTTPException(502, STRIPE_DOWN) from exc
    stored = db.get_user(user["id"]) or user
    return {"pending": not plans.is_plus(stored), "plan": plan_payload(stored)}


@router.post("/api/billing/portal", response_model=BillingRedirect)
def portal(user: User = Depends(current_user), _: None = Depends(limit_billing)) -> JsonObject:
    require_configured()
    customer = user["stripe_customer_id"]
    if not customer:
        raise HTTPException(409, "Você ainda não tem uma assinatura para gerenciar.")
    try:
        url = billing.create_portal(customer, f"{web_base()}/configuracoes#plano")
    except billing.StripeError as exc:
        raise HTTPException(502, STRIPE_DOWN) from exc
    return {"url": url}
