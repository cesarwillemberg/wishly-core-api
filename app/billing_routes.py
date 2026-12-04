"""Wishly Plus through Stripe: the offers, the hosted Checkout page and the customer portal.

Payment happens on Stripe's own pages; the site only sends the person there and back. Without
`STRIPE_SECRET_KEY` these routes answer 404 (and the offers say nothing is for sale), so the API can
ship before payments are switched on. Like `account_routes.py`, the models are published.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from app import billing, billing_db, db, plans
from app.account_routes import web_base
from app.auth import current_user
from app.limit import limit_billing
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
