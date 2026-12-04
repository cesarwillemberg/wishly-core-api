"""Wishly Plus through Stripe. Stripe itself is a fake httpx transport; nothing leaves the machine."""

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import httpx
import pytest

from app import billing, plans


def _auth(client, email="ana@example.com", password="senha-forte"):
    from app import db
    from app.auth import hash_password

    db.register_user(email.strip().lower(), hash_password(password))
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


def _stored(user_id):
    from app import db

    found = db.get_user(user_id)
    assert found is not None
    return found


class FakeStripe:
    """Answers the Stripe calls the API makes and remembers them."""

    def __init__(self):
        self.calls = []
        self.subscriptions = {}
        self.sessions = {}
        self.fail = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        body = dict(parse_qsl(request.content.decode())) if request.content else {}
        query = dict(parse_qsl(request.url.query.decode())) if request.url.query else {}
        self.calls.append((request.method, path, body, dict(request.headers), query))
        if path in self.fail:
            return httpx.Response(402, json={"error": {"type": "card_error", "code": "x", "message": "no"}})
        if path == "/customers":
            return httpx.Response(200, json={"id": "cus_123"})
        if path.startswith("/prices/"):
            price = path.rsplit("/", 1)[1]
            amount = {"price_m": 1190, "price_y": 9190}.get(price)
            interval = {"price_m": "month", "price_y": "year"}.get(price)
            return httpx.Response(
                200, json={"id": price, "unit_amount": amount, "currency": "brl", "recurring": {"interval": interval}}
            )
        if path == "/checkout/sessions" and request.method == "POST":
            return httpx.Response(200, json={"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"})
        if path.startswith("/checkout/sessions/"):
            found = self.sessions.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"error": {}})
        if path == "/billing_portal/sessions":
            return httpx.Response(200, json={"url": "https://billing.stripe.com/p/session/1"})
        if path.startswith("/subscriptions/"):
            found = self.subscriptions.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"error": {}})
        if path == "/subscriptions":
            mine = [sub for sub in self.subscriptions.values() if sub.get("customer") == query.get("customer")]
            return httpx.Response(200, json={"data": mine})
        return httpx.Response(404, json={"error": {"type": "invalid_request_error"}})

    def posted(self, path):
        return [call[2] for call in self.calls if call[0] == "POST" and call[1] == path]


@pytest.fixture()
def stripe(monkeypatch):
    fake = FakeStripe()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_fake")
    monkeypatch.setenv("STRIPE_PRICE_PLUS_MONTHLY", "price_m")
    monkeypatch.setenv("STRIPE_PRICE_PLUS_YEARLY", "price_y")
    monkeypatch.setattr(billing, "transport", httpx.MockTransport(fake.handler))
    billing.clear_price_cache()
    yield fake
    billing.clear_price_cache()


# --- Pure helpers ---


def test_stripe_form_encoding_nests_keys_and_lists():
    pairs = billing.encode(
        {
            "mode": "subscription",
            "line_items": [{"price": "p", "quantity": 1}],
            "payment_method_types": ["card", "pix"],
            "metadata": {"user_id": "u1"},
            "skip": None,
            "flag": True,
        }
    )
    assert pairs == [
        ("mode", "subscription"),
        ("line_items[0][price]", "p"),
        ("line_items[0][quantity]", "1"),
        ("payment_method_types[0]", "card"),
        ("payment_method_types[1]", "pix"),
        ("metadata[user_id]", "u1"),
        ("flag", "true"),
    ]


def test_webhook_signatures_are_checked_with_the_secret_and_a_time_window():
    payload = b'{"id":"evt_1"}'
    header = billing.sign_webhook(payload, "whsec_x", 1_000)
    billing.verify_webhook(payload, header, "whsec_x", now=1_100)
    for bad_header, secret, now in (
        (header, "whsec_other", 1_100),
        (header, "whsec_x", 1_000 + billing.SIGNATURE_TOLERANCE + 1),
        ("t=1000", "whsec_x", 1_000),
        (None, "whsec_x", 1_000),
        (header, "", 1_000),
    ):
        with pytest.raises(billing.InvalidSignature):
            billing.verify_webhook(payload, bad_header, secret, now=now)
    with pytest.raises(billing.InvalidSignature):
        billing.verify_webhook(b'{"id":"evt_2"}', header, "whsec_x", now=1_000)


def test_the_period_is_read_from_the_items_or_the_subscription():
    assert billing.subscription_period({"current_period_start": 1, "current_period_end": 2}) == (1, 2)
    nested = {"items": {"data": [{"current_period_start": 10, "current_period_end": 20}]}}
    assert billing.subscription_period(nested) == (10, 20)
    assert billing.subscription_period({}) == (None, None)


def test_what_each_subscription_status_grants():
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert plans.plus_until_for("active", start, end) == end + timedelta(days=3)
    assert plans.plus_until_for("trialing", start, end) == end + timedelta(days=3)
    assert plans.plus_until_for("past_due", start, end) == start + timedelta(days=7)
    for status in ("canceled", "unpaid", "incomplete", "incomplete_expired", "paused", None):
        assert plans.plus_until_for(status, start, end) is None


# --- Offers, Checkout and the portal ---


def test_without_a_stripe_key_nothing_is_for_sale(client, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    headers, _user = _auth(client)
    assert client.get("/api/billing/offers", headers=headers).json() == {"available": False, "offers": []}
    assert client.post("/api/billing/checkout", json={"kind": "plus_monthly"}, headers=headers).status_code == 404
    assert client.post("/api/billing/portal", headers=headers).status_code == 404


def test_offers_come_from_the_stripe_prices(client, stripe):
    headers, _user = _auth(client)
    body = client.get("/api/billing/offers", headers=headers).json()
    assert body == {
        "available": True,
        "offers": [
            {"kind": "plus_monthly", "price_cents": 1190, "currency": "brl", "interval": "month"},
            {"kind": "plus_yearly", "price_cents": 9190, "currency": "brl", "interval": "year"},
        ],
    }
    client.get("/api/billing/offers", headers=headers)
    # The prices are kept for an hour.
    assert len([call for call in stripe.calls if call[1].startswith("/prices/")]) == 2


def test_checkout_opens_a_hosted_page_by_card_or_pix_automatico(client, stripe):
    headers, user = _auth(client)
    response = client.post("/api/billing/checkout", json={"kind": "plus_yearly"}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"url": "https://checkout.stripe.com/c/pay/cs_1"}
    assert _stored(user["id"])["stripe_customer_id"] == "cus_123"

    [sent] = stripe.posted("/checkout/sessions")
    assert sent["mode"] == "subscription"
    assert sent["customer"] == "cus_123"
    assert sent["client_reference_id"] == user["id"]
    assert sent["line_items[0][price]"] == "price_y"
    assert (sent["payment_method_types[0]"], sent["payment_method_types[1]"]) == ("card", "pix")
    assert sent["payment_method_options[pix][mandate_options][payment_schedule]"] == "yearly"
    assert sent["payment_method_options[pix][mandate_options][amount]"] == "9190"
    assert sent["subscription_data[metadata][user_id]"] == user["id"]
    assert sent["success_url"] == "https://wishly.example/plano/obrigado?session_id={CHECKOUT_SESSION_ID}"
    assert sent["cancel_url"] == "https://wishly.example/plano"
    headers_sent = stripe.calls[-1][3]
    assert headers_sent["stripe-version"] == billing.API_VERSION
    assert headers_sent["authorization"] == "Bearer sk_test_fake"

    # The customer is made once.
    assert client.post("/api/billing/checkout", json={"kind": "plus_monthly"}, headers=headers).status_code == 200
    assert len(stripe.posted("/customers")) == 1
    monthly = stripe.posted("/checkout/sessions")[-1]
    assert monthly["payment_method_options[pix][mandate_options][payment_schedule]"] == "monthly"


def test_checkout_refuses_a_bad_kind_and_an_active_subscriber(client, stripe):
    from app import db

    headers, user = _auth(client)
    assert client.post("/api/billing/checkout", json={"kind": "gold"}, headers=headers).status_code == 400
    until = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE users SET plus_status = 'active', plus_until = ? WHERE id = ?", (until, user["id"]))
    refused = client.post("/api/billing/checkout", json={"kind": "plus_monthly"}, headers=headers)
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Você já tem o Wishly Plus. Gerencie a assinatura nas configurações."


def test_a_stripe_failure_is_a_502_in_portuguese(client, stripe):
    headers, _user = _auth(client)
    stripe.fail.add("/checkout/sessions")
    failed = client.post("/api/billing/checkout", json={"kind": "plus_monthly"}, headers=headers)
    assert failed.status_code == 502
    assert failed.json()["detail"] == "Não foi possível abrir o pagamento agora. Tente de novo em instantes."


def test_the_portal_needs_a_customer(client, stripe):
    headers, _user = _auth(client)
    assert client.post("/api/billing/portal", headers=headers).status_code == 409
    client.post("/api/billing/checkout", json={"kind": "plus_monthly"}, headers=headers)
    portal = client.post("/api/billing/portal", headers=headers)
    assert portal.status_code == 200
    assert portal.json() == {"url": "https://billing.stripe.com/p/session/1"}
    [sent] = stripe.posted("/billing_portal/sessions")
    assert sent == {"customer": "cus_123", "return_url": "https://wishly.example/configuracoes#plano"}


def test_billing_routes_publish_their_models():
    from app.main import app

    paths = app.openapi()["paths"]
    for path, method, model in (
        ("/api/billing/offers", "get", "OffersResponse"),
        ("/api/billing/checkout", "post", "BillingRedirect"),
        ("/api/billing/portal", "post", "BillingRedirect"),
    ):
        schema = paths[path][method]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema == {"$ref": f"#/components/schemas/{model}"}
    assert json.dumps(paths).count("/api/billing/webhook") == 0
