"""Wishly Plus through Stripe. Stripe itself is a fake httpx transport; nothing leaves the machine."""

import json
import logging
import random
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


# What a session POST gets when it lists Pix and the account cannot take Pix. The real shape is not
# confirmed yet (design "Diagnosis result"); this is the one design D5 assumes.
PIX_OFF_ERROR = {
    "error": {
        "type": "invalid_request_error",
        "code": "payment_method_unactivated",
        "param": "payment_method_types",
        "message": "The payment method `pix` is not activated for your account.",
    }
}


class FakeStripe:
    """Answers the Stripe calls the API makes and remembers them.

    The switches below are off by default, so a test that does not set them sees the same answers as
    before: `with_product` adds `product` to price answers, `pix_off` refuses any session POST that
    lists Pix, `session_answers` scripts the next session POST answers (oldest first; an exception
    there is raised, as when Stripe cannot be reached), and a session GET with
    `expand[0]=payment_intent` swaps the stored intent id for `payment_intents[id]`.
    """

    def __init__(self):
        self.calls = []
        self.subscriptions = {}
        self.sessions = {}
        self.payment_intents = {}
        self.fail = set()
        self.with_product = False
        self.pix_off = False
        self.session_answers: list[httpx.Response | Exception] = []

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
            amount = {"price_m": 1190, "price_y": 9190, "price_pl": 3190, "price_ps": 1690, "price_pe": 1500}.get(price)
            interval = {"price_m": "month", "price_y": "year"}.get(price)
            answer = {"id": price, "unit_amount": amount, "currency": "brl", "recurring": {"interval": interval}}
            if self.with_product:
                answer["product"] = "prod_plus"
            return httpx.Response(200, json=answer)
        if path == "/checkout/sessions" and request.method == "POST":
            if self.session_answers:
                answer = self.session_answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            methods = [value for key, value in body.items() if key.startswith("payment_method_types[")]
            if self.pix_off and "pix" in methods:
                return httpx.Response(400, json=PIX_OFF_ERROR)
            return httpx.Response(200, json={"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"})
        if path.startswith("/checkout/sessions/"):
            found = self.sessions.get(path.rsplit("/", 1)[1])
            if found and query.get("expand[0]") == "payment_intent":
                intent = found.get("payment_intent")
                if isinstance(intent, str) and intent in self.payment_intents:
                    found = {**found, "payment_intent": self.payment_intents[intent]}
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
    monkeypatch.setenv("STRIPE_PRICE_PASS_LIST", "price_pl")
    monkeypatch.setenv("STRIPE_PRICE_PASS_SANTA", "price_ps")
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
            {"kind": "pass_list", "price_cents": 3190, "currency": "brl", "interval": None},
            {"kind": "pass_santa", "price_cents": 1690, "currency": "brl", "interval": None},
        ],
    }
    client.get("/api/billing/offers", headers=headers)
    # The prices are kept for an hour.
    assert len([call for call in stripe.calls if call[1].startswith("/prices/")]) == 4


def test_plus_checkout_is_card_only_unless_pix_automatico_is_on(client, stripe):
    headers, _user = _auth(client)
    assert client.post("/api/billing/checkout", json={"kind": "plus_monthly"}, headers=headers).status_code == 200
    [sent] = stripe.posted("/checkout/sessions")
    assert sent["payment_method_types[0]"] == "card"
    assert "payment_method_types[1]" not in sent
    assert not [key for key in sent if key.startswith("payment_method_options")]


def test_checkout_opens_a_hosted_page_by_card_or_pix_automatico(client, stripe, monkeypatch):
    monkeypatch.setenv("STRIPE_PIX_AUTOMATICO", "1")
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


# --- Webhooks and the return from Checkout ---

DAY = 86_400


def _subscription(fake, sub_id="sub_1", status="active", customer="cus_123", user_id=None, days=30):
    now = int(datetime.now(timezone.utc).timestamp())
    fake.subscriptions[sub_id] = {
        "id": sub_id,
        "customer": customer,
        "status": status,
        "metadata": {"user_id": user_id} if user_id else {},
        "items": {"data": [{"current_period_start": now - DAY, "current_period_end": now + days * DAY}]},
    }
    return fake.subscriptions[sub_id]


def _send(client, event, secret="whsec_test_fake", signature=None):
    payload = json.dumps(event).encode()
    header = signature or billing.sign_webhook(payload, secret, int(datetime.now(timezone.utc).timestamp()))
    return client.post(
        "/api/billing/webhook",
        content=payload,
        headers={"stripe-signature": header, "content-type": "application/json"},
    )


def _event(event_id, kind, source):
    return {"id": event_id, "type": kind, "data": {"object": source}}


def _completed(user_id, sub_id="sub_1", customer="cus_123"):
    return {
        "id": "cs_1",
        "mode": "subscription",
        "client_reference_id": user_id,
        "customer": customer,
        "subscription": sub_id,
        "status": "complete",
    }


def test_a_completed_checkout_turns_plus_on(client, stripe):
    headers, user = _auth(client)
    _subscription(stripe)
    response = _send(client, _event("evt_1", "checkout.session.completed", _completed(user["id"])))
    assert response.status_code == 200, response.text
    stored = _stored(user["id"])
    assert stored["stripe_customer_id"] == "cus_123"
    assert stored["stripe_subscription_id"] == "sub_1" and stored["plus_status"] == "active"
    assert plans.is_plus(stored)
    assert client.get("/api/me", headers=headers).json()["plan"] == "plus"


def test_a_repeated_event_is_applied_once(client, stripe):
    _headers, user = _auth(client)
    _subscription(stripe)
    event = _event("evt_1", "checkout.session.completed", _completed(user["id"]))
    assert _send(client, event).status_code == 200
    reads = len([call for call in stripe.calls if call[1] == "/subscriptions/sub_1"])
    again = _send(client, event)
    assert again.status_code == 200 and again.json() == {"received": True, "duplicate": True}
    assert len([call for call in stripe.calls if call[1] == "/subscriptions/sub_1"]) == reads


def test_bad_signatures_and_a_missing_secret_are_refused(client, stripe, monkeypatch):
    event = _event("evt_1", "customer.subscription.updated", {"id": "sub_1"})
    assert _send(client, event, secret="whsec_wrong").status_code == 400
    assert _send(client, event, signature="t=1,v1=abc").status_code == 400
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET")
    assert _send(client, event).status_code == 404


def test_cancelling_ends_plus_and_records_when(client, stripe):
    _headers, user = _auth(client)
    _subscription(stripe)
    _send(client, _event("evt_1", "checkout.session.completed", _completed(user["id"])))
    _subscription(stripe, status="canceled")
    assert _send(client, _event("evt_2", "customer.subscription.deleted", {"id": "sub_1"})).status_code == 200
    stored = _stored(user["id"])
    assert stored["plus_status"] == "canceled" and stored["plus_until"] is None
    assert stored["plus_ended_at"] is not None
    assert not plans.is_plus(stored)


def test_events_out_of_order_keep_the_current_state(client, stripe):
    _headers, user = _auth(client)
    _subscription(stripe, status="canceled")
    stripe.subscriptions["sub_1"]["metadata"] = {"user_id": user["id"]}
    # A late "updated" event arrives after the subscription was canceled: Stripe's answer wins.
    _send(client, _event("evt_9", "customer.subscription.updated", {"id": "sub_1", "status": "active"}))
    stored = _stored(user["id"])
    assert stored["plus_status"] == "canceled" and not plans.is_plus(stored)


def test_a_failed_renewal_keeps_plus_for_a_few_days(client, stripe):
    _headers, user = _auth(client)
    _subscription(stripe)
    _send(client, _event("evt_1", "checkout.session.completed", _completed(user["id"])))
    _subscription(stripe, status="past_due")
    invoice = {"id": "in_1", "parent": {"subscription_details": {"subscription": "sub_1"}}}
    assert _send(client, _event("evt_2", "invoice.payment_failed", invoice)).status_code == 200
    stored = _stored(user["id"])
    assert stored["plus_status"] == "past_due" and plans.is_plus(stored)


def test_an_old_subscription_ending_does_not_end_the_new_one(client, stripe):
    _headers, user = _auth(client)
    _subscription(stripe, sub_id="sub_new")
    _send(client, _event("evt_1", "checkout.session.completed", _completed(user["id"], sub_id="sub_new")))
    _subscription(stripe, sub_id="sub_old", status="canceled")
    _send(client, _event("evt_2", "customer.subscription.deleted", {"id": "sub_old"}))
    stored = _stored(user["id"])
    assert stored["stripe_subscription_id"] == "sub_new" and plans.is_plus(stored)


def test_stripe_down_during_an_event_asks_for_a_retry(client, stripe):
    _headers, user = _auth(client)
    event = _event("evt_1", "checkout.session.completed", _completed(user["id"]))
    stripe.fail.add("/subscriptions/sub_1")
    assert _send(client, event).status_code == 503
    stripe.fail.clear()
    _subscription(stripe)
    # The first attempt rolled back, so the retry is not a duplicate.
    assert _send(client, event).json() == {"received": True}
    assert plans.is_plus(_stored(user["id"]))


def test_back_from_checkout_the_site_asks_stripe_directly(client, stripe):
    headers, user = _auth(client)
    _subscription(stripe)
    stripe.sessions["cs_1"] = _completed(user["id"])
    synced = client.post("/api/billing/sync", json={"session_id": "cs_1"}, headers=headers)
    assert synced.status_code == 200, synced.text
    assert synced.json()["pending"] is False
    assert synced.json()["plan"]["plan"] == "plus"
    assert _stored(user["id"])["stripe_customer_id"] == "cus_123"


def test_sync_waits_for_a_pix_that_has_not_settled(client, stripe):
    headers, user = _auth(client)
    _subscription(stripe, status="incomplete")
    stripe.sessions["cs_1"] = _completed(user["id"])
    synced = client.post("/api/billing/sync", json={"session_id": "cs_1"}, headers=headers)
    assert synced.status_code == 200
    assert synced.json()["pending"] is True and synced.json()["plan"]["plan"] == "free"


def test_sync_only_reads_the_account_own_session(client, stripe):
    headers, _user = _auth(client)
    _other_headers, other = _auth(client, "bia@example.com")
    stripe.sessions["cs_1"] = _completed(other["id"])
    for session_id in ("cs_1", "cs_unknown", "not-a-session", ""):
        refused = client.post("/api/billing/sync", json={"session_id": session_id}, headers=headers)
        assert refused.status_code == 404, session_id


# --- Event passes ---


@pytest.fixture()
def plans_on(monkeypatch):
    monkeypatch.setenv("WISHLY_PLANS_START", "2026-01-01T00:00:00+00:00")


def _lists(client, headers):
    return client.get("/api/lists", headers=headers).json()["lists"]


def _paid_pass(user_id, target_id, kind="pass_list", session_id="cs_pass", status="paid"):
    return {
        "id": session_id,
        "mode": "payment",
        "client_reference_id": user_id,
        "customer": "cus_123",
        "payment_status": status,
        "status": "complete",
        "metadata": {"user_id": user_id, "kind": kind, "target_id": target_id},
    }


def test_offers_include_the_passes_but_need_plus_to_be_available(client, stripe, monkeypatch):
    headers, _user = _auth(client)
    monkeypatch.delenv("STRIPE_PRICE_PLUS_MONTHLY")
    monkeypatch.delenv("STRIPE_PRICE_PLUS_YEARLY")
    body = client.get("/api/billing/offers", headers=headers).json()
    assert body["available"] is False
    assert [offer["kind"] for offer in body["offers"]] == ["pass_list", "pass_santa"]


def test_a_pass_checkout_is_a_one_off_payment_for_an_own_target(client, stripe):
    headers, user = _auth(client)
    list_id = _lists(client, headers)[0]["id"]
    response = client.post("/api/billing/checkout", json={"kind": "pass_list", "target_id": list_id}, headers=headers)
    assert response.status_code == 200, response.text
    [sent] = stripe.posted("/checkout/sessions")
    assert sent["mode"] == "payment"
    assert sent["line_items[0][price]"] == "price_pl"
    assert sent["metadata[target_id]"] == list_id and sent["metadata[kind]"] == "pass_list"
    assert sent["payment_intent_data[metadata][user_id]"] == user["id"]
    assert sent["cancel_url"] == f"https://wishly.example/list/{list_id}"
    assert "payment_method_options[pix][mandate_options][payment_schedule]" not in sent

    other, _other_user = _auth(client, "bia@example.com")
    foreign = _lists(client, other)[0]["id"]
    for body in ({"kind": "pass_list", "target_id": foreign}, {"kind": "pass_santa", "target_id": foreign}):
        assert client.post("/api/billing/checkout", json=body, headers=headers).status_code == 404


def test_a_pass_bought_on_the_plans_page_returns_there_when_cancelled(client, stripe):
    headers, _user = _auth(client)
    list_id = _lists(client, headers)[0]["id"]
    group = client.post(
        "/api/secret-santa/groups",
        json={"name": "Firma", "participants": ["Ana", "Bia", "Caio"], "exclusions": []},
        headers=headers,
    ).json()
    cases = [
        ({"kind": "pass_list", "target_id": list_id, "back": "plano"}, "/plano"),
        ({"kind": "pass_santa", "target_id": group["id"], "back": " Plano "}, "/plano"),
        # Without `back`, or with anything else, the pass returns to its list or group.
        ({"kind": "pass_list", "target_id": list_id}, f"/list/{list_id}"),
        ({"kind": "pass_list", "target_id": list_id, "back": "https://evil.example"}, f"/list/{list_id}"),
        ({"kind": "pass_santa", "target_id": group["id"], "back": "/list/x"}, f"/amigo-secreto/{group['id']}"),
        # Plus always returns to the plans page.
        ({"kind": "plus_monthly", "back": "https://evil.example"}, "/plano"),
    ]
    for body, back in cases:
        response = client.post("/api/billing/checkout", json=body, headers=headers)
        assert response.status_code == 200, response.text
        sent = stripe.posted("/checkout/sessions")[-1]
        assert sent["cancel_url"] == f"https://wishly.example{back}", body


def test_a_paid_pass_takes_the_list_out_of_the_limits(client, stripe, plans_on):
    headers, user = _auth(client)
    first = _lists(client, headers)[0]["id"]
    second = client.post("/api/lists", json={"name": "Casamento"}, headers=headers).json()["id"]
    assert client.post("/api/lists", json={"name": "Chá"}, headers=headers).status_code == 402
    assert client.post(f"/api/lists/{first}/share", headers=headers).status_code == 200
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 402

    event = {"id": "evt_p1", "type": "checkout.session.completed", "data": {"object": _paid_pass(user["id"], second)}}
    assert _send(client, event).status_code == 200
    # The list with a pass counts for nothing: it can be shared, and there is room for one more list.
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 200
    assert client.post("/api/lists", json={"name": "Chá"}, headers=headers).status_code == 201
    plan = client.get("/api/me/plan", headers=headers).json()
    assert plan["passes"][0]["kind"] == "list" and plan["passes"][0]["target_id"] == second
    assert plan["usage"]["own_lists"] == 2 and plan["usage"]["shared_lists"] == 1
    # A second pass for the same list is refused, and a repeated event adds nothing.
    again = client.post("/api/billing/checkout", json={"kind": "pass_list", "target_id": second}, headers=headers)
    assert again.status_code == 409
    assert _send(client, event).json()["duplicate"] is True


def test_a_pix_pass_is_granted_when_the_payment_settles(client, stripe, plans_on):
    headers, user = _auth(client)
    list_id = _lists(client, headers)[0]["id"]
    unpaid = _paid_pass(user["id"], list_id, status="unpaid")
    _send(client, {"id": "evt_a", "type": "checkout.session.completed", "data": {"object": unpaid}})
    assert client.get("/api/me/plan", headers=headers).json()["passes"] == []
    stripe.sessions["cs_pass"] = unpaid
    waiting = client.post("/api/billing/sync", json={"session_id": "cs_pass"}, headers=headers).json()
    assert waiting["pending"] is True and waiting["purchase"] == "pass_list" and waiting["target_id"] == list_id

    paid = _paid_pass(user["id"], list_id)
    _send(client, {"id": "evt_b", "type": "checkout.session.async_payment_succeeded", "data": {"object": paid}})
    assert len(client.get("/api/me/plan", headers=headers).json()["passes"]) == 1
    stripe.sessions["cs_pass"] = paid
    assert client.post("/api/billing/sync", json={"session_id": "cs_pass"}, headers=headers).json()["pending"] is False


def test_an_expired_pass_counts_again(client, stripe, plans_on):
    from app import db

    headers, user = _auth(client)
    second = client.post("/api/lists", json={"name": "Casamento"}, headers=headers).json()["id"]
    _send(
        client,
        {"id": "evt_p", "type": "checkout.session.completed", "data": {"object": _paid_pass(user["id"], second)}},
    )
    assert client.post("/api/lists", json={"name": "Chá"}, headers=headers).status_code == 201
    with db.connect() as conn:
        conn.execute("UPDATE event_passes SET expires_at = ?", ("2026-01-02T00:00:00+00:00",))
    assert client.get("/api/me/plan", headers=headers).json()["usage"]["own_lists"] == 3
    assert client.post("/api/lists", json={"name": "Outra"}, headers=headers).status_code == 402


def test_a_secret_santa_pass_lifts_the_size_and_the_group_limit(client, stripe, plans_on):
    headers, user = _auth(client)
    names = [f"Pessoa {n}" for n in range(1, 9)]
    group = client.post(
        "/api/secret-santa/groups", json={"name": "Firma", "participants": names, "exclusions": []}, headers=headers
    ).json()
    add = f"/api/secret-santa/groups/{group['id']}/participants"
    assert client.post(add, json={"name": "Nona"}, headers=headers).status_code == 402
    pass_session = _paid_pass(user["id"], group["id"], kind="pass_santa")
    _send(client, {"id": "evt_s", "type": "checkout.session.completed", "data": {"object": pass_session}})
    assert client.post(add, json={"name": "Nona"}, headers=headers).status_code == 201
    assert client.post(f"/api/secret-santa/{group['slug']}/join", json={"name": "Décima"}).status_code == 201
    # The group with a pass no longer takes the one free slot.
    other = client.post(
        "/api/secret-santa/groups",
        json={"name": "Família", "participants": names[:3], "exclusions": []},
        headers=headers,
    )
    assert other.status_code == 201
    granted = client.get("/api/me/plan", headers=headers).json()["passes"][0]
    assert granted["kind"] == "santa" and granted["expires_at"] == group["delete_after"]


def test_plus_subscribers_are_not_sold_a_pass(client, stripe):
    from app import db

    headers, user = _auth(client)
    list_id = _lists(client, headers)[0]["id"]
    until = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE users SET plus_status = 'active', plus_until = ? WHERE id = ?", (until, user["id"]))
    refused = client.post("/api/billing/checkout", json={"kind": "pass_list", "target_id": list_id}, headers=headers)
    assert refused.status_code == 409


# --- Payment method choice (Property 1: Bug Condition) ---
#
# These encode the fixed behavior of the santa-pass-checkout-fix spec. They were written to fail on
# the code from before the fix (exploration), and pass once the fix is in.

PIX_UNAVAILABLE = "O pagamento por Pix não está disponível agora. Escolha Cartão para continuar."
PASS_KINDS = ("pass_santa", "pass_list")
STORED_CUSTOMERS = (None, "cus_stored")


def _own_target(client, headers, kind):
    """The account's own secret Santa group, or its first list ("Minha lista")."""
    if kind == "pass_list":
        return _lists(client, headers)[0]["id"]
    group = client.post(
        "/api/secret-santa/groups",
        json={"name": "Firma", "participants": ["Ana", "Bia", "Caio"], "exclusions": []},
        headers=headers,
    )
    assert group.status_code == 201, group.text
    return group.json()["id"]


def _store_customer(user_id, customer):
    from app import db

    if customer:
        with db.connect() as conn:
            conn.execute("UPDATE users SET stripe_customer_id = ? WHERE id = ?", (customer, user_id))


def _methods(sent):
    return [sent[key] for key in sorted(sent) if key.startswith("payment_method_types[")]


@pytest.mark.parametrize("customer", STORED_CUSTOMERS)
@pytest.mark.parametrize("method", ("card", None))
@pytest.mark.parametrize("kind", PASS_KINDS)
def test_method_choice_card_pass_opens_without_pix(client, stripe, kind, method, customer):
    """**Validates: Requirements 1.1, 1.2, 1.4, 2.1, 2.2**"""
    stripe.pix_off = True
    headers, user = _auth(client)
    _store_customer(user["id"], customer)
    target = _own_target(client, headers, kind)
    body = {"kind": kind, "target_id": target}
    if method is not None:
        body["method"] = method
    response = client.post("/api/billing/checkout", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["url"].startswith("https://")
    [sent] = stripe.posted("/checkout/sessions")
    assert _methods(sent) == ["card"]
    assert not [key for key in sent if key.startswith("payment_method_options")]
    assert sent["customer"] == (customer or "cus_123")


@pytest.mark.parametrize("pix_off", (False, True))
@pytest.mark.parametrize("customer", STORED_CUSTOMERS)
@pytest.mark.parametrize("kind", PASS_KINDS)
def test_method_choice_pix_pass_asks_for_pix_only(client, stripe, kind, customer, pix_off):
    """**Validates: Requirements 1.3, 1.6, 2.3, 2.5**"""
    stripe.pix_off = pix_off
    headers, user = _auth(client)
    _store_customer(user["id"], customer)
    target = _own_target(client, headers, kind)
    response = client.post(
        "/api/billing/checkout", json={"kind": kind, "target_id": target, "method": "pix"}, headers=headers
    )
    [sent] = stripe.posted("/checkout/sessions")
    assert _methods(sent) == ["pix"]
    assert sent["payment_method_options[pix][expires_after_seconds]"] == "3600"
    if pix_off:
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == PIX_UNAVAILABLE
    else:
        assert response.status_code == 200, response.text
        assert response.json()["url"].startswith("https://")


@pytest.mark.parametrize("customer", STORED_CUSTOMERS)
def test_method_choice_pix_yearly_is_a_one_time_payment(client, stripe, customer):
    """**Validates: Requirements 1.5, 2.7**"""
    stripe.with_product = True
    headers, user = _auth(client)
    _store_customer(user["id"], customer)
    response = client.post("/api/billing/checkout", json={"kind": "plus_yearly", "method": "pix"}, headers=headers)
    assert response.status_code == 200, response.text
    [sent] = stripe.posted("/checkout/sessions")
    assert sent["mode"] == "payment"
    assert _methods(sent) == ["pix"]
    assert sent["line_items[0][price_data][unit_amount]"] == "9190"
    assert sent["line_items[0][price_data][currency]"] == "brl"
    assert sent["line_items[0][price_data][product]"] == "prod_plus"
    assert sent["metadata[kind]"] == "plus_yearly"
    assert not [key for key in sent if key.startswith("subscription_data")]


@pytest.mark.parametrize(
    ("kind", "method", "detail"),
    (
        *((kind, "boleto", "Escolha Cartão ou Pix.") for kind in (*PASS_KINDS, "plus_monthly", "plus_yearly")),
        ("plus_monthly", "pix", "O plano mensal é só no cartão. Para pagar por Pix, escolha o plano anual."),
    ),
)
def test_method_choice_refuses_bad_methods_before_stripe(client, stripe, kind, method, detail):
    """**Validates: Requirements 2.20**"""
    headers, _user = _auth(client)
    body = {"kind": kind, "method": method}
    if kind in PASS_KINDS:
        body["target_id"] = _own_target(client, headers, kind)
    response = client.post("/api/billing/checkout", json=body, headers=headers)
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == detail
    assert stripe.calls == []


def _months_later(moment, months):
    """The same day `months` later, or the month's last day (29 Feb + 12 months is 28 Feb)."""
    import calendar

    total = moment.month - 1 + months
    year, month = moment.year + total // 12, total % 12 + 1
    return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))


def test_method_choice_paid_pix_year_turns_plus_on(client, stripe):
    """**Validates: Requirements 1.5, 2.8**"""
    headers, user = _auth(client)
    session = {
        "id": "cs_year",
        "mode": "payment",
        "client_reference_id": user["id"],
        "customer": "cus_123",
        "payment_status": "paid",
        "status": "complete",
        "payment_method_types": ["pix"],
        "metadata": {"user_id": user["id"], "kind": "plus_yearly"},
    }
    before = datetime.now(timezone.utc)
    assert _send(client, _event("evt_year", "checkout.session.completed", session)).status_code == 200
    after = datetime.now(timezone.utc)
    plan = client.get("/api/me/plan", headers=headers).json()
    assert plan["plan"] == "plus"
    assert plan["plus_status"] == "pix_year"
    until = datetime.fromisoformat(plan["plus_until"])
    assert _months_later(before, 12) - timedelta(seconds=1) <= until <= _months_later(after, 12) + timedelta(seconds=1)


def test_method_choice_subscription_event_keeps_the_pix_year(client, stripe):
    """**Validates: Requirements 2.18**"""
    from app import db

    _headers, user = _auth(client)
    now = datetime.now(timezone.utc)
    end = (now + timedelta(days=200)).isoformat()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO plus_pix_years (id, user_id, stripe_session_id, starts_at, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("pix_1", user["id"], "cs_year", (now - timedelta(days=165)).isoformat(), end, now.isoformat()),
        )
        conn.execute(
            "UPDATE users SET stripe_customer_id = 'cus_123', stripe_subscription_id = 'sub_1',"
            " plus_status = 'pix_year', plus_until = ? WHERE id = ?",
            (end, user["id"]),
        )
    _subscription(stripe, status="canceled", user_id=user["id"])
    assert _send(client, _event("evt_del", "customer.subscription.deleted", {"id": "sub_1"})).status_code == 200
    stored = _stored(user["id"])
    assert stored["plus_until"] == end
    assert stored["plus_status"] == "pix_year"


def test_method_choice_sync_says_an_expired_pix_failed(client, stripe):
    """**Validates: Requirements 1.7, 2.13**"""
    headers, user = _auth(client)
    list_id = _lists(client, headers)[0]["id"]
    expired = {
        **_paid_pass(user["id"], list_id, session_id="cs_pix", status="unpaid"),
        "status": "expired",
        "payment_method_types": ["pix"],
        "payment_intent": "pi_1",
    }
    stripe.sessions["cs_pix"] = expired
    stripe.payment_intents["pi_1"] = {"id": "pi_1", "status": "canceled"}
    synced = client.post("/api/billing/sync", json={"session_id": "cs_pix"}, headers=headers)
    assert synced.status_code == 200, synced.text
    body = synced.json()
    assert body["pending"] is False
    assert body.get("failed") is True
    assert body.get("method") == "pix"


def _pix_year_until(user_id, end, session_id="cs_year"):
    """The account holds Plus from a Pix year ending at `end` and has no subscription."""
    from app import db

    now = datetime.now(timezone.utc)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO plus_pix_years (id, user_id, stripe_session_id, starts_at, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (f"pix_{session_id}", user_id, session_id, now.isoformat(), end.isoformat(), now.isoformat()),
        )
        conn.execute(
            "UPDATE users SET plus_status = 'pix_year', plus_until = ? WHERE id = ?", (end.isoformat(), user_id)
        )


@pytest.mark.parametrize("kind", ("plus_monthly", "plus_yearly"))
@pytest.mark.parametrize("ahead", (timedelta(hours=1), timedelta(hours=49), timedelta(days=365)))
def test_method_choice_trial_end_waits_for_the_pix_year(client, stripe, kind, ahead):
    """**Validates: Requirements 2.17**"""
    headers, user = _auth(client)
    before = datetime.now(timezone.utc)
    end = before + ahead
    _pix_year_until(user["id"], end)
    response = _checkout(client, headers, kind, "card")
    after = datetime.now(timezone.utc)
    assert response.status_code == 200, response.text
    [sent] = stripe.posted("/checkout/sessions")
    trial_end = int(sent["subscription_data[trial_end]"])
    if ahead > billing.TRIAL_MIN:
        assert trial_end == int(end.timestamp())
    else:
        # Stripe needs 48 hours: never charge during a paid Pix day, at most one extra day free.
        earliest = int((before + billing.TRIAL_MIN).timestamp())
        assert earliest <= trial_end <= int((after + billing.TRIAL_MIN).timestamp())
    assert sent["subscription_data[metadata][kind]"] == kind
    assert _methods(sent) == ["card"]


def test_method_choice_trial_end_refuses_a_pix_end_too_far(client, stripe):
    """**Validates: Requirements 2.17**"""
    from app import santa_mail

    headers, user = _auth(client)
    end = datetime.now(timezone.utc) + timedelta(days=731)
    _pix_year_until(user["id"], end)
    response = _checkout(client, headers, "plus_monthly")
    assert response.status_code == 409
    data = santa_mail.long_date(end.isoformat())
    assert response.json()["detail"] == (
        f"Seu Wishly Plus já está pago até {data}. Assine no cartão mais perto dessa data."
    )
    assert stripe.posted("/checkout/sessions") == []


def test_method_choice_trial_end_is_left_out_after_the_pix_year(client, stripe):
    """**Validates: Requirements 3.1, 3.2**"""
    headers, user = _auth(client)
    _pix_year_until(user["id"], datetime.now(timezone.utc) - timedelta(days=1))
    assert _checkout(client, headers, "plus_monthly").status_code == 200
    [sent] = stripe.posted("/checkout/sessions")
    assert "subscription_data[trial_end]" not in sent


# --- Everything outside the bug condition (Property 2: Preservation) ---
#
# Recorded on the code from before the santa-pass-checkout-fix spec (observation first) and kept
# after the fix. They leave out what the fix changes on purpose, such as which payment methods a
# pass session lists. The older tests above (webhooks, passes, `sync` 404s, the portal) are part of
# this baseline too.

WEB = "https://wishly.example"
SUCCESS_URL = f"{WEB}/plano/obrigado?session_id={{CHECKOUT_SESSION_ID}}"
STRIPE_DOWN = "Não foi possível abrir o pagamento agora. Tente de novo em instantes."
ALREADY_PLUS = "Você já tem o Wishly Plus. Gerencie a assinatura nas configurações."
UNAVAILABLE = "O pagamento ainda não está disponível."
CHECKOUT_URL = "https://checkout.stripe.com/c/pay/cs_1"
CARD_SESSIONS = tuple(
    (kind, method) for kind in ("plus_monthly", "plus_yearly", *PASS_KINDS) for method in (None, "card")
)
PIX_SESSIONS = (("pass_list", "pix"), ("pass_santa", "pix"), ("plus_yearly", "pix"))


def _checkout(client, headers, kind, method=None, target=None):
    body = {"kind": kind}
    if target is not None:
        body["target_id"] = target
    if method is not None:
        body["method"] = method
    return client.post("/api/billing/checkout", json=body, headers=headers)


def _targets(client, headers):
    return {kind: _own_target(client, headers, kind) for kind in PASS_KINDS}


@pytest.mark.parametrize("automatico", (False, True))
@pytest.mark.parametrize("method", (None, "card"))
@pytest.mark.parametrize("kind", ("plus_monthly", "plus_yearly"))
def test_preserve_plus_checkout_sends_the_same_session(client, stripe, monkeypatch, kind, method, automatico):
    """**Validates: Requirements 3.1, 3.2, 3.18, 3.21**"""
    if automatico:
        monkeypatch.setenv("STRIPE_PIX_AUTOMATICO", "1")
    headers, user = _auth(client)
    response = _checkout(client, headers, kind, method)
    assert response.status_code == 200, response.text
    assert response.json() == {"url": CHECKOUT_URL}
    price, amount, schedule = {
        "plus_monthly": ("price_m", "1190", "monthly"),
        "plus_yearly": ("price_y", "9190", "yearly"),
    }[kind]
    assert [(call[0], call[1]) for call in stripe.calls] == [
        ("GET", f"/prices/{price}"),
        ("POST", "/customers"),
        ("POST", "/checkout/sessions"),
    ]
    expected = {
        "mode": "subscription",
        "customer": "cus_123",
        "client_reference_id": user["id"],
        "line_items[0][price]": price,
        "line_items[0][quantity]": "1",
        "payment_method_types[0]": "card",
        "metadata[user_id]": user["id"],
        "metadata[kind]": kind,
        "subscription_data[metadata][user_id]": user["id"],
        "subscription_data[metadata][kind]": kind,
        "locale": "pt-BR",
        "success_url": SUCCESS_URL,
        "cancel_url": f"{WEB}/plano",
    }
    if automatico:
        expected |= {
            "payment_method_types[1]": "pix",
            "payment_method_options[pix][mandate_options][amount]": amount,
            "payment_method_options[pix][mandate_options][amount_type]": "maximum",
            "payment_method_options[pix][mandate_options][currency]": "brl",
            "payment_method_options[pix][mandate_options][payment_schedule]": schedule,
            "payment_method_options[pix][mandate_options][reference]": "Wishly Plus",
        }
    assert stripe.posted("/checkout/sessions") == [expected]
    assert stripe.calls[-1][3]["stripe-version"] == billing.API_VERSION


@pytest.mark.parametrize("method", (None, "card", "pix"))
def test_preserve_early_answers_call_no_stripe(client, stripe, monkeypatch, method):
    """**Validates: Requirements 3.3, 3.4, 3.5, 3.6, 3.7, 3.8**"""
    from app import db, plan_db

    headers, user = _auth(client)
    other, _other_user = _auth(client, "bia@example.com")
    foreign = _targets(client, other)
    own = _targets(client, headers)
    later = (datetime.now(timezone.utc) + timedelta(days=300)).isoformat()
    plan_db.add_pass(user["id"], "list", own["pass_list"], "cs_had_list", later)
    plan_db.add_pass(user["id"], "santa", own["pass_santa"], "cs_had_santa", later)
    fresh = {
        "pass_list": client.post("/api/lists", json={"name": "Casamento"}, headers=headers).json()["id"],
        "pass_santa": _own_target(client, headers, "pass_santa"),
    }
    stripe.calls.clear()

    def expect(kind, target, status, detail):
        response = _checkout(client, headers, kind, method, target)
        assert (response.status_code, response.json()["detail"]) == (status, detail), (kind, target, method)

    for kind in ("gold", "", "plus_weekly"):
        expect(kind, None, 400, "Escolha o plano mensal ou o anual.")
    for target in (foreign["pass_santa"], "nope", ""):
        expect("pass_santa", target, 404, "Grupo não encontrado.")
    for target in (foreign["pass_list"], "nope", ""):
        expect("pass_list", target, 404, "Lista não encontrada.")
    for kind in PASS_KINDS:
        expect(kind, own[kind], 409, "Este evento já está liberado.")

    # Price not set: plus_monthly with Pix is a 400 about the method after the fix, so it is left out.
    for name in (
        "STRIPE_PRICE_PLUS_MONTHLY",
        "STRIPE_PRICE_PLUS_YEARLY",
        "STRIPE_PRICE_PASS_LIST",
        "STRIPE_PRICE_PASS_SANTA",
    ):
        monkeypatch.delenv(name)
    for kind in ("plus_monthly", "plus_yearly", *PASS_KINDS):
        if (kind, method) != ("plus_monthly", "pix"):
            expect(kind, fresh.get(kind), 404, UNAVAILABLE)
    # Billing off: answered before anything else.
    monkeypatch.delenv("STRIPE_SECRET_KEY")
    for kind in ("plus_monthly", "plus_yearly", *PASS_KINDS):
        expect(kind, fresh.get(kind), 404, UNAVAILABLE)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")

    # A live subscription, also for Plus yearly by Pix.
    until = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE users SET plus_status = 'active', plus_until = ? WHERE id = ?", (until, user["id"]))
    for kind in ("plus_monthly", "plus_yearly", *PASS_KINDS):
        if (kind, method) != ("plus_monthly", "pix"):
            expect(kind, fresh.get(kind), 409, ALREADY_PLUS)
    assert stripe.calls == []


def _refusal(rng):
    """A Stripe failure that is not "Pix is unavailable": no answer, or a refusal on another field."""
    status = rng.choice((0, 402, 429, 500))
    if status == 0:
        return httpx.ConnectError("unreachable")
    error = {
        "type": rng.choice(("card_error", "api_error", "idempotency_error")),
        "param": rng.choice(("line_items[0][price]", "customer", "mode")),
        "message": "no",
    }
    code = rng.choice((None, "resource_missing", "parameter_invalid_empty", "rate_limit"))
    if code is not None:
        error["code"] = code
    return httpx.Response(status, json={"error": error})


@pytest.mark.parametrize("seed", range(8))
def test_preserve_other_refusals_are_stripe_down(client, stripe, seed):
    """**Validates: Requirements 3.9**"""
    rng = random.Random(seed)
    stripe.with_product = True
    headers, _user = _auth(client)
    targets = _targets(client, headers)
    requests = [*CARD_SESSIONS, *PIX_SESSIONS]
    rng.shuffle(requests)
    for kind, method in requests:
        before = len(stripe.posted("/checkout/sessions"))
        stripe.session_answers = [_refusal(rng)]
        response = _checkout(client, headers, kind, method, targets.get(kind))
        assert response.status_code == 502, (seed, kind, method, response.text)
        assert response.json()["detail"] == STRIPE_DOWN
        assert len(stripe.posted("/checkout/sessions")) == before + 1
        assert stripe.session_answers == []


def test_preserve_card_refusals_and_bad_urls_are_stripe_down(client, stripe):
    """**Validates: Requirements 3.9**"""
    stripe.with_product = True
    headers, _user = _auth(client)
    targets = _targets(client, headers)
    # A card session is never read as a Pix refusal, even when Stripe objects to the method list.
    cases = [(kind, method, httpx.Response(400, json=PIX_OFF_ERROR)) for kind, method in CARD_SESSIONS]
    for kind, method in (*CARD_SESSIONS, *PIX_SESSIONS):
        cases.append((kind, method, httpx.Response(200, json={"id": "cs_1", "url": "http://checkout.stripe.com/x"})))
        cases.append((kind, method, httpx.Response(200, json={"id": "cs_1"})))
    for kind, method, answer in cases:
        stripe.session_answers = [answer]
        response = _checkout(client, headers, kind, method, targets.get(kind))
        assert response.status_code == 502, (kind, method, response.text)
        assert response.json()["detail"] == STRIPE_DOWN
        assert stripe.session_answers == []


@pytest.mark.parametrize("kind", ("plus_monthly", "pass_list"))
def test_preserve_the_customer_is_made_once_and_kept(client, stripe, kind):
    """**Validates: Requirements 3.10**"""
    headers, user = _auth(client)
    target = _lists(client, headers)[0]["id"] if kind == "pass_list" else None
    stripe.session_answers = [httpx.Response(500, json={"error": {"type": "api_error"}})]
    assert _checkout(client, headers, kind, target=target).status_code == 502
    [made] = [call for call in stripe.calls if call[1] == "/customers"]
    assert made[0] == "POST"
    assert made[2] == {"email": "ana@example.com", "metadata[user_id]": user["id"]}
    assert made[3]["idempotency-key"] == f"customer/{user['id']}"
    assert _stored(user["id"])["stripe_customer_id"] == "cus_123"
    assert _checkout(client, headers, kind, target=target).status_code == 200
    assert len(stripe.posted("/customers")) == 1
    assert [sent["customer"] for sent in stripe.posted("/checkout/sessions")] == ["cus_123", "cus_123"]


@pytest.mark.parametrize("method", (None, "card"))
@pytest.mark.parametrize("kind", ("plus_monthly", "plus_yearly", *PASS_KINDS))
def test_preserve_a_stored_customer_is_reused(client, stripe, kind, method):
    """**Validates: Requirements 3.10**"""
    headers, user = _auth(client)
    _store_customer(user["id"], "cus_stored")
    target = _own_target(client, headers, kind) if kind in PASS_KINDS else None
    assert _checkout(client, headers, kind, method, target).status_code == 200
    assert stripe.posted("/customers") == []
    [sent] = stripe.posted("/checkout/sessions")
    assert sent["customer"] == "cus_stored"


@pytest.mark.parametrize("method", (None, "card", "pix"))
@pytest.mark.parametrize("kind", PASS_KINDS)
def test_preserve_pass_session_metadata_locale_and_urls(client, stripe, kind, method):
    """**Validates: Requirements 3.11, 3.21**"""
    headers, user = _auth(client)
    target = _own_target(client, headers, kind)
    response = _checkout(client, headers, kind, method, target)
    assert response.status_code == 200, response.text
    assert response.json() == {"url": CHECKOUT_URL}
    [sent] = stripe.posted("/checkout/sessions")
    back = f"/list/{target}" if kind == "pass_list" else f"/amigo-secreto/{target}"
    expected = {
        "mode": "payment",
        "customer": "cus_123",
        "client_reference_id": user["id"],
        "line_items[0][price]": {"pass_list": "price_pl", "pass_santa": "price_ps"}[kind],
        "line_items[0][quantity]": "1",
        "metadata[user_id]": user["id"],
        "metadata[kind]": kind,
        "metadata[target_id]": target,
        "payment_intent_data[metadata][user_id]": user["id"],
        "payment_intent_data[metadata][kind]": kind,
        "payment_intent_data[metadata][target_id]": target,
        "locale": "pt-BR",
        "success_url": SUCCESS_URL,
        "cancel_url": f"{WEB}{back}",
    }
    assert {key: sent.get(key) for key in expected} == expected
    assert not [key for key in sent if key.startswith(("subscription_data", "line_items[0][price_data]"))]
    assert stripe.calls[-1][3]["stripe-version"] == billing.API_VERSION


SUBSCRIPTION_STATUSES = (
    "active",
    "trialing",
    "past_due",
    "canceled",
    "unpaid",
    "incomplete",
    "incomplete_expired",
    "paused",
    None,
)


@pytest.mark.parametrize("seed", range(4))
def test_preserve_save_subscription_writes_the_same_row(client, seed):
    """**Validates: Requirements 3.2, 3.13**"""
    from app import billing_db, db

    rng = random.Random(seed)
    _headers, user = _auth(client)
    assert billing_db.save_subscription("nobody", "sub_1", "active", None) is None

    def moment(now):
        return rng.choice((None, now - timedelta(days=rng.randint(1, 400)), now + timedelta(days=rng.randint(1, 400))))

    for _ in range(25):
        now = datetime.now(timezone.utc)
        previous, grant = moment(now), moment(now)
        ended_before = rng.choice((None, "2026-01-02T00:00:00+00:00"))
        status = rng.choice(SUBSCRIPTION_STATUSES)
        subscription = rng.choice((None, "sub_1", "sub_2"))
        with db.connect() as conn:
            conn.execute(
                "UPDATE users SET plus_until = ?, plus_ended_at = ?, plus_status = 'old',"
                " stripe_subscription_id = 'sub_old' WHERE id = ?",
                (previous.isoformat() if previous else None, ended_before, user["id"]),
            )
        started = db.utc_now()
        stored = billing_db.save_subscription(user["id"], subscription, status, grant)
        assert stored is not None
        case = (seed, previous, grant, status)
        assert stored["stripe_subscription_id"] == subscription, case
        assert stored["plus_status"] == status, case
        assert stored["plus_until"] == (grant.isoformat() if grant else None), case
        if previous is not None and previous > now and (grant is None or grant <= now):
            assert stored["plus_ended_at"] is not None and stored["plus_ended_at"] >= started, case
        else:
            assert stored["plus_ended_at"] == ended_before, case


def test_preserve_offers_are_the_same_when_prices_carry_a_product(client, stripe):
    """**Validates: Requirements 3.16**"""
    stripe.with_product = True
    headers, _user = _auth(client)
    assert client.get("/api/billing/offers", headers=headers).json() == {
        "available": True,
        "offers": [
            {"kind": "plus_monthly", "price_cents": 1190, "currency": "brl", "interval": "month"},
            {"kind": "plus_yearly", "price_cents": 9190, "currency": "brl", "interval": "year"},
            {"kind": "pass_list", "price_cents": 3190, "currency": "brl", "interval": None},
            {"kind": "pass_santa", "price_cents": 1690, "currency": "brl", "interval": None},
        ],
    }


@pytest.mark.parametrize("seed", range(10))
def test_preserve_refusal_logs_carry_no_message_or_sent_value(stripe, caplog, seed):
    """**Validates: Requirements 3.15** (design Property 9; `param=` is asserted once the log carries it)"""
    rng = random.Random(seed)
    marker = f"marker-{seed}-{rng.randrange(10**9)}"
    error = {"message": f"{marker} cus_123 price_ps 9190 prod_plus"}
    for field, options in (
        ("type", ("invalid_request_error", "card_error", "api_error", "idempotency_error")),
        ("code", ("resource_missing", "parameter_invalid_empty", "payment_method_unactivated")),
        ("param", ("customer", "line_items[0][price]", "payment_method_types")),
    ):
        if rng.random() < 0.8:
            error[field] = rng.choice(options)
    stripe.session_answers = [httpx.Response(rng.choice((400, 402, 404, 429, 500)), json={"error": error})]
    params = {
        "customer": "cus_123",
        "line_items": [{"price": "price_ps", "price_data": {"unit_amount": 9190, "product": "prod_plus"}}],
    }
    caplog.set_level(logging.WARNING, logger="wishly.billing")
    with pytest.raises(billing.StripeError) as raised:
        billing.request("POST", "/checkout/sessions", params)
    assert "refused" in caplog.text
    assert "type=" in caplog.text and "code=" in caplog.text and "param=" in caplog.text
    assert f"param={error.get('param')}" in caplog.text
    assert (raised.value.error_type, raised.value.code, raised.value.param) == (
        error.get("type"),
        error.get("code"),
        error.get("param"),
    )
    for sent in (marker, "cus_123", "price_ps", "9190", "prod_plus", "sk_test_fake"):
        assert sent not in caplog.text, (seed, sent)


def test_stripe_error_defaults_keep_existing_calls_valid():
    plain = billing.StripeError(0, "down")
    assert (plain.status, str(plain), plain.code, plain.error_type, plain.param) == (0, "down", None, None, None)
    full = billing.StripeError(400, "msg", "parameter_unknown", error_type="invalid_request_error", param="x")
    assert (full.code, full.error_type, full.param) == ("parameter_unknown", "invalid_request_error", "x")


def test_stripe_error_ignores_non_string_fields(stripe, caplog):
    error = {"message": "secret", "type": 7, "code": ["a"], "param": {"p": 1}}
    stripe.session_answers = [httpx.Response(400, json={"error": error})]
    caplog.set_level(logging.WARNING, logger="wishly.billing")
    with pytest.raises(billing.StripeError) as raised:
        billing.request("POST", "/checkout/sessions", {})
    assert (raised.value.error_type, raised.value.code, raised.value.param) == (None, None, None)
    assert "type=None code=None param=None" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    ("status", "error_type", "code", "param"),
    (
        (400, "invalid_request_error", None, "payment_method_types"),
        (400, "invalid_request_error", "parameter_invalid_string", "payment_method_types[0]"),
        (400, "invalid_request_error", "payment_method_unactivated", None),
        (400, "invalid_request_error", "payment_method_unsupported_type", "mode"),
    ),
)
def test_pix_refused_true_for_pix_not_available(status, error_type, code, param):
    assert billing.pix_refused(billing.StripeError(status, "m", code, error_type=error_type, param=param))


@pytest.mark.parametrize(
    ("status", "error_type", "code", "param"),
    (
        (0, None, None, None),
        (402, "invalid_request_error", None, "payment_method_types"),
        (500, "api_error", "payment_method_unactivated", None),
        (400, "card_error", None, "payment_method_types"),
        (400, None, "payment_method_unactivated", None),
        (400, "invalid_request_error", "resource_missing", "line_items[0][price]"),
        (400, "invalid_request_error", None, "customer"),
        (400, "invalid_request_error", None, None),
    ),
)
def test_pix_refused_false_for_other_refusals(status, error_type, code, param):
    assert not billing.pix_refused(billing.StripeError(status, "m", code, error_type=error_type, param=param))


def test_pix_year_line_item_copies_the_yearly_price():
    price = {"id": "price_y", "unit_amount": 9190, "currency": "brl", "product": "prod_plus", "recurring": {}}
    assert billing.pix_year_line_item(price) == {
        "price_data": {"currency": "brl", "unit_amount": 9190, "product": "prod_plus"},
        "quantity": 1,
    }


@pytest.mark.parametrize("product", (None, "", {"id": "prod_plus"}))
def test_pix_year_line_item_without_product_is_a_stripe_failure(caplog, product):
    price = {"id": "price_y", "unit_amount": 9190, "currency": "brl"}
    if product is not None:
        price["product"] = product
    with caplog.at_level(logging.WARNING, logger="wishly.billing"), pytest.raises(billing.StripeError) as raised:
        billing.pix_year_line_item(price)
    assert raised.value.status == 502
    assert not billing.pix_refused(raised.value)
    assert "stripe price plus_yearly has no product" in caplog.text


# --- Pix years ---


@pytest.mark.parametrize(
    ("moment", "months", "expected"),
    (
        ("2027-01-31T10:00:00+00:00", 1, "2027-02-28T10:00:00+00:00"),
        ("2028-02-29T10:00:00+00:00", 12, "2029-02-28T10:00:00+00:00"),
        ("2027-12-15T23:59:00+00:00", 1, "2028-01-15T23:59:00+00:00"),
        ("2027-03-31T00:00:00+00:00", 12, "2028-03-31T00:00:00+00:00"),
    ),
)
def test_add_months_keeps_the_day_or_the_month_end(moment, months, expected):
    """**Validates: Requirements 2.8, 2.9**"""
    assert plans.add_months(datetime.fromisoformat(moment), months) == datetime.fromisoformat(expected)


def test_add_pix_year_counts_one_session_once_and_adds_up(client):
    """**Validates: Requirements 2.9, 2.10, 2.11**"""
    from app import billing_db, db

    _headers, user = _auth(client)
    assert billing_db.pix_end(user["id"]) is None
    assert billing_db.add_pix_year("nobody", "cs_x", 12) is False
    before = datetime.now(timezone.utc)
    assert billing_db.add_pix_year(user["id"], "cs_a", 12) is True
    first = billing_db.pix_end(user["id"])
    assert first is not None and _months_later(before, 12) <= first
    assert billing_db.add_pix_year(user["id"], "cs_a", 12) is False
    assert billing_db.pix_end(user["id"]) == first
    assert billing_db.add_pix_year(user["id"], "cs_b", 12) is True
    assert billing_db.pix_end(user["id"]) == _months_later(first, 12)
    with db.connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM plus_pix_years WHERE user_id = ?", (user["id"],)).fetchone()
    assert count["n"] == 2
    stored = _stored(user["id"])
    assert stored["plus_status"] == "pix_year"
    assert stored["plus_until"] == _months_later(first, 12).isoformat()


def test_add_pix_year_keeps_a_live_subscription_status(client):
    """**Validates: Requirements 2.9**"""
    from app import billing_db, db

    _headers, user = _auth(client)
    later = (datetime.now(timezone.utc) + timedelta(days=900)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE users SET plus_status = 'active', plus_until = ? WHERE id = ?", (later, user["id"]))
    assert billing_db.add_pix_year(user["id"], "cs_a", 12) is True
    stored = _stored(user["id"])
    assert stored["plus_status"] == "active"
    assert stored["plus_until"] == later


def _pix_row(user_id, end, session_id="cs_year"):
    from app import db

    now = datetime.now(timezone.utc)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO plus_pix_years (id, user_id, stripe_session_id, starts_at, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                f"pix_{session_id}",
                user_id,
                session_id,
                (end - timedelta(days=365)).isoformat(),
                end.isoformat(),
                now.isoformat(),
            ),
        )


def test_save_subscription_status_with_a_grant_in_the_future(client):
    """**Validates: Requirements 2.18**"""
    from app import billing_db

    _headers, user = _auth(client)
    now = datetime.now(timezone.utc)
    pix = now + timedelta(days=100)
    _pix_row(user["id"], pix)
    shorter = billing_db.save_subscription(user["id"], "sub_1", "trialing", now + timedelta(days=10))
    assert shorter is not None
    assert (shorter["plus_status"], shorter["plus_until"]) == ("trialing", pix.isoformat())
    longer = now + timedelta(days=400)
    stored = billing_db.save_subscription(user["id"], "sub_1", "active", longer)
    assert stored is not None
    assert (stored["plus_status"], stored["plus_until"]) == ("active", longer.isoformat())


def test_save_subscription_status_with_only_the_pix_year_in_the_future(client):
    """**Validates: Requirements 2.18**"""
    from app import billing_db

    _headers, user = _auth(client)
    now = datetime.now(timezone.utc)
    pix = now + timedelta(days=100)
    _pix_row(user["id"], pix)
    for grant in (None, now - timedelta(days=3)):
        stored = billing_db.save_subscription(user["id"], "sub_1", "canceled", grant)
        assert stored is not None
        assert (stored["plus_status"], stored["plus_until"]) == ("pix_year", pix.isoformat())
        assert stored["stripe_subscription_id"] == "sub_1"
        assert stored["plus_ended_at"] is None


def test_save_subscription_status_with_nothing_in_the_future(client):
    """**Validates: Requirements 2.18, 3.2**"""
    from app import billing_db

    _headers, user = _auth(client)
    now = datetime.now(timezone.utc)
    _pix_row(user["id"], now - timedelta(days=5))
    billing_db.save_subscription(user["id"], "sub_1", "active", now + timedelta(days=30))
    past = now - timedelta(days=2)
    stored = billing_db.save_subscription(user["id"], "sub_1", "canceled", past)
    assert stored is not None
    assert (stored["plus_status"], stored["plus_until"]) == ("canceled", past.isoformat())
    assert stored["plus_ended_at"] is not None


# --- Property 3: a paid Pix year grants or extends Plus exactly once ---


class _Clock:
    """The moment `billing_db` and `plans` read as now; the webhook signature and the session keep real time."""

    def __init__(self, moment):
        self.moment = moment

    def advance(self, rng):
        if rng.random() < 0.4:
            return
        self.moment += timedelta(days=rng.randint(0, 600), seconds=rng.randint(0, DAY - 1))


def _pix_session(user_id, session_id, customer, paid):
    return {
        "id": session_id,
        "mode": "payment",
        "client_reference_id": user_id,
        "customer": customer,
        "payment_status": "paid" if paid else "unpaid",
        "status": "complete" if paid else "open",
        "payment_method_types": ["pix"],
        "metadata": {"user_id": user_id, "kind": "plus_yearly"},
    }


PAID_ROUTES = ("checkout.session.completed", "checkout.session.async_payment_succeeded", "sync")
UNPAID_ROUTES = (
    "checkout.session.completed",
    "checkout.session.async_payment_failed",
    "checkout.session.expired",
    "sync",
)


def test_pix_year_grants_once_and_extends_from_the_later_end(client, stripe, monkeypatch):
    """**Property 3: Bug Condition** - A paid Pix year grants or extends Plus exactly once.

    **Validates: Requirements 2.8, 2.9, 2.10, 2.11, 2.19**
    """
    from app import billing_db, db
    from app.auth import hash_password, issue_token

    clock = _Clock(datetime.now(timezone.utc))

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.moment

    monkeypatch.setattr(billing_db, "datetime", _Now)
    monkeypatch.setattr(plans, "now_utc", lambda: clock.moment)
    password = hash_password("senha-forte")

    for seed in range(200):
        rng = random.Random(seed)
        user = db.register_user(f"pix{seed}@example.com", password)
        headers = {"Authorization": f"Bearer {issue_token(user['id'], user['email'], user['token_version'])}"}
        customer = f"cus_pix_{seed}"
        k = rng.randint(1, 3)
        applications = []
        for index in range(k):
            session = _pix_session(user["id"], f"cs_pix_{seed}_{index}", customer, paid=True)
            stripe.sessions[session["id"]] = session
            applications += [(session, rng.choice(PAID_ROUTES)) for _ in range(rng.randint(1, 3))]
        for index in range(rng.randint(0, 2)):
            session = _pix_session(user["id"], f"cs_unpaid_{seed}_{index}", customer, paid=False)
            stripe.sessions[session["id"]] = session
            applications += [(session, rng.choice(UNPAID_ROUTES)) for _ in range(rng.randint(1, 2))]
        rng.shuffle(applications)

        expected = None
        granted = set()
        for number, (session, route) in enumerate(applications):
            clock.advance(rng)
            case = (seed, number, session["id"], route, clock.moment.isoformat())
            if route == "sync":
                response = client.post("/api/billing/sync", json={"session_id": session["id"]}, headers=headers)
            else:
                response = _send(client, _event(f"evt_pix_{seed}_{number}", route, session))
            assert response.status_code == 200, (case, response.text)
            if session["payment_status"] == "paid" and session["id"] not in granted:
                granted.add(session["id"])
                base = clock.moment if expected is None else max(clock.moment, expected)
                expected = _months_later(base, 12)

        case = (seed, k, [(s["id"], r) for s, r in applications])
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT stripe_session_id FROM plus_pix_years WHERE user_id = ?", (user["id"],)
            ).fetchall()
        assert sorted(row["stripe_session_id"] for row in rows) == sorted(granted), case
        assert len(rows) == k, case
        assert billing_db.pix_end(user["id"]) == expected, case
        assert expected is not None, case
        stored = _stored(user["id"])
        until = plans.parse_moment(stored["plus_until"])
        assert until is not None and until >= expected, case
        assert stored["plus_status"] == "pix_year", case
        if expected > clock.moment:
            plan = client.get("/api/me/plan", headers=headers).json()
            assert (plan["plan"], plan["plus_status"]) == ("plus", "pix_year"), case
        clock.moment = expected + timedelta(seconds=1)
        assert client.get("/api/me/plan", headers=headers).json()["plan"] == "free", case


# --- Property 4: card subscriptions never cut or double-charge a Pix year ---

SUBSCRIPTION_STATES = ("trialing", "active", "past_due", "canceled", "unpaid", "incomplete", "incomplete_expired")
SUBSCRIPTION_ROUTES = (
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "customer.subscription.paused",
    "customer.subscription.resumed",
    "invoice.paid",
    "invoice.payment_failed",
    "checkout.session.completed",
    "sync",
)
LIVE_STATUSES = frozenset({"active", "trialing", "past_due"})


def _pix_ahead(rng):
    """How far the Pix end is: under Stripe's 48 hours, within the trial range, or past 730 days."""
    choice = rng.random()
    if choice < 0.15:
        return timedelta(seconds=rng.randint(60, 49 * 3600))
    if choice < 0.9:
        return timedelta(days=rng.randint(2, 729), seconds=rng.randint(0, DAY - 1))
    return timedelta(days=rng.randint(731, 800))


def _grant(status, start, end):
    """What a subscription state grants, written apart from `plans.plus_until_for`."""
    grace = timedelta(days=plans.PLUS_GRACE_DAYS)
    if status in {"active", "trialing"}:
        return end + grace
    if status == "past_due":
        return min(start + timedelta(days=plans.PAST_DUE_GRACE_DAYS), end + grace)
    return None


def test_card_subscriptions_never_cut_or_double_charge_a_pix_year(client, stripe, monkeypatch):
    """**Property 4: Bug Condition** - Card subscriptions never cut or double-charge a Pix year.

    **Validates: Requirements 2.17, 2.18**
    """
    from app import billing_db, billing_routes, db
    from app.auth import hash_password, issue_token

    clock = _Clock(datetime.now(timezone.utc))

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.moment

    monkeypatch.setattr(billing_db, "datetime", _Now)
    monkeypatch.setattr(billing_routes, "datetime", _Now)
    monkeypatch.setattr(plans, "now_utc", lambda: clock.moment)
    password = hash_password("senha-forte")

    for seed in range(200):
        rng = random.Random(seed)
        clock.moment = datetime.now(timezone.utc).replace(microsecond=0)
        user = db.register_user(f"sub{seed}@example.com", password)
        headers = {"Authorization": f"Bearer {issue_token(user['id'], user['email'], user['token_version'])}"}
        customer = f"cus_s4_{seed}"
        billing_db.set_customer(user["id"], customer)
        pix = clock.moment + _pix_ahead(rng)
        _pix_year_until(user["id"], pix, session_id=f"cs_s4_year_{seed}")
        subs = [f"sub_s4_{seed}_{index}" for index in range(rng.randint(1, 3))]
        stored_sub = None
        expected = pix
        steps = []

        def check_checkout(step):
            kind = rng.choice(("plus_monthly", "plus_yearly"))
            before = len(stripe.posted("/checkout/sessions"))
            response = _checkout(client, headers, kind, rng.choice((None, "card")))
            sent = stripe.posted("/checkout/sessions")[before:]
            case = (seed, step, kind, pix.isoformat(), clock.moment.isoformat(), steps)
            if _stored(user["id"])["plus_status"] in LIVE_STATUSES:
                assert (response.status_code, response.json()["detail"]) == (409, ALREADY_PLUS), case
                assert sent == [], case
            elif pix - clock.moment > billing.TRIAL_MAX:
                assert response.status_code == 409, (case, response.text)
                assert sent == [], case
            else:
                assert response.status_code == 200, (case, response.text)
                [body] = sent
                wanted = int(max(pix, clock.moment + billing.TRIAL_MIN).timestamp())
                assert int(body["subscription_data[trial_end]"]) == wanted, case

        check_checkout("start")
        for number in range(rng.randint(1, 8)):
            sub_id = rng.choice(subs)
            if sub_id not in stripe.subscriptions or rng.random() < 0.7:
                start = clock.moment - timedelta(days=rng.randint(0, 400), seconds=rng.randint(0, DAY - 1))
                end = start + timedelta(days=rng.randint(1, 800))
                stripe.subscriptions[sub_id] = {
                    "id": sub_id,
                    "customer": customer,
                    "status": rng.choice(SUBSCRIPTION_STATES),
                    "metadata": {"user_id": user["id"]},
                    "items": {
                        "data": [
                            {
                                "current_period_start": int(start.timestamp()),
                                "current_period_end": int(end.timestamp()),
                            }
                        ]
                    },
                }
            current = stripe.subscriptions[sub_id]
            period = current["items"]["data"][0]
            start = datetime.fromtimestamp(period["current_period_start"], tz=timezone.utc)
            end = datetime.fromtimestamp(period["current_period_end"], tz=timezone.utc)
            grant = _grant(current["status"], start, end)
            route = rng.choice(SUBSCRIPTION_ROUTES)
            # The payload may be late or out of order: its status is noise, Stripe's answer counts.
            stale = {"id": sub_id, "customer": customer, "status": rng.choice(SUBSCRIPTION_STATES)}
            steps.append((number, sub_id, route, current["status"], start.isoformat(), end.isoformat()))
            case = (seed, pix.isoformat(), clock.moment.isoformat(), steps)
            if route == "sync":
                session_id = f"cs_s4_{seed}_{number}"
                stripe.sessions[session_id] = {**_completed(user["id"], sub_id, customer), "id": session_id}
                response = client.post("/api/billing/sync", json={"session_id": session_id}, headers=headers)
            elif route == "checkout.session.completed":
                session = {**_completed(user["id"], sub_id, customer), "id": f"cs_s4_{seed}_{number}"}
                response = _send(client, _event(f"evt_s4_{seed}_{number}", route, session))
            elif route.startswith("invoice."):
                invoice = {"id": f"in_{seed}_{number}", "parent": {"subscription_details": {"subscription": sub_id}}}
                response = _send(client, _event(f"evt_s4_{seed}_{number}", route, invoice))
            else:
                response = _send(client, _event(f"evt_s4_{seed}_{number}", route, stale))
            assert response.status_code == 200, (case, response.text)

            if not (stored_sub is not None and stored_sub != sub_id and grant is None):
                stored_sub = sub_id
                expected = max(grant, pix) if grant is not None else pix
            stored = _stored(user["id"])
            until = plans.parse_moment(stored["plus_until"])
            assert until is not None and until >= pix, case
            assert until == expected, (case, stored["plus_until"], expected.isoformat())
            assert stored["stripe_subscription_id"] == stored_sub, case

            if rng.random() < 0.3:
                clock.moment += (pix - clock.moment) * rng.uniform(0, 0.9)
            if rng.random() < 0.3:
                check_checkout(number)


# --- Property 5: the return page always ends in a clear state ---

SESSION_STATES = ("open", "complete", "expired")
PAYMENT_STATES = ("paid", "unpaid", "no_payment_required")
INTENT_STATES = (
    "requires_payment_method",
    "requires_confirmation",
    "requires_action",
    "processing",
    "requires_capture",
    "succeeded",
    "canceled",
)
METHOD_TYPES = (None, [], ["card"], ["pix"], ["card", "pix"], ["pix", "card"], ["boleto"])
PAYMENT_KINDS = ("plus_monthly", "plus_yearly", "pass_list", "pass_santa")


def _random_session(rng, user_id, session_id, fake):
    """A Checkout session in any state; its payment intent (if any) is stored in the fake."""
    mode = rng.choice(("payment", "subscription"))
    session = {
        "id": session_id,
        "mode": mode,
        "client_reference_id": user_id,
        "customer": f"cus_{session_id}",
        "status": rng.choice(SESSION_STATES),
        "payment_status": rng.choice(PAYMENT_STATES),
    }
    types = rng.choice(METHOD_TYPES)
    if types is not None:
        session["payment_method_types"] = list(types)
    intent = None
    if mode == "payment":
        kind = rng.choice(PAYMENT_KINDS)
        session["metadata"] = {"user_id": user_id, "kind": kind, "target_id": f"target_{session_id}"}
        choice = rng.random()
        if choice < 0.6:
            intent = rng.choice(INTENT_STATES)
            fake.payment_intents[f"pi_{session_id}"] = {"id": f"pi_{session_id}", "status": intent}
            session["payment_intent"] = f"pi_{session_id}"
        elif choice < 0.8:
            session["payment_intent"] = None
    else:
        session["metadata"] = {"user_id": user_id, "kind": rng.choice(("plus_monthly", "plus_yearly"))}
        if rng.random() < 0.8:
            sub_id = f"sub_{session_id}"
            _subscription(fake, sub_id, rng.choice(SUBSCRIPTION_STATES), session["customer"], user_id)
            session["subscription"] = sub_id
    fake.sessions[session_id] = session
    return session, intent


def test_sync_always_answers_paid_waiting_or_not_paid(client, stripe):
    """**Property 5: Bug Condition** - The return page always ends in a clear state.

    **Validates: Requirements 2.12, 2.13**
    """
    from app import db
    from app.auth import hash_password, issue_token

    password = hash_password("senha-forte")
    for seed in range(200):
        rng = random.Random(seed)
        user = db.register_user(f"sync{seed}@example.com", password)
        headers = {"Authorization": f"Bearer {issue_token(user['id'], user['email'], user['token_version'])}"}
        for index in range(rng.randint(1, 3)):
            session, intent = _random_session(rng, user["id"], f"cs_s5_{seed}_{index}", stripe)
            case = (seed, index, {k: v for k, v in session.items() if k != "client_reference_id"}, intent)
            response = client.post("/api/billing/sync", json={"session_id": session["id"]}, headers=headers)
            assert response.status_code == 200, (case, response.text)
            body = response.json()
            state = (body["pending"], body["failed"])
            assert state in {(False, False), (True, False), (False, True)}, (case, body)

            types = session.get("payment_method_types")
            single = types[0] if isinstance(types, list) and len(types) == 1 else None
            assert body["method"] == (single if single in {"card", "pix"} else None), (case, body)

            kind = session["metadata"]["kind"]
            is_plus_kind = kind in {"plus_monthly", "plus_yearly"}
            assert body["purchase"] == ("plus" if is_plus_kind else kind), (case, body)
            if is_plus_kind:
                assert body["target_id"] is None, (case, body)

            if session["mode"] == "payment":
                paid = session["payment_status"] == "paid"
                refused = intent in {"canceled", "requires_payment_method"}
                failed = not paid and (session["status"] == "expired" or refused)
                expected = (False, False) if paid else (False, True) if failed else (True, False)
                assert state == expected, (case, body)
            else:
                assert body["failed"] is False, (case, body)
                assert body["pending"] is (not plans.is_plus(_stored(user["id"]))), (case, body)


# --- Reminder before a Pix year ends ---


@pytest.mark.parametrize(("ahead", "picked"), ((8, False), (7, True), (1, True), (-1, False)))
def test_pix_reminder_picks_years_ending_within_seven_days(client, ahead, picked):
    """**Validates: Requirements 2.16**"""
    from app import billing_db

    _headers, user = _auth(client)
    now = datetime.now(timezone.utc)
    _pix_year_until(user["id"], now + timedelta(days=ahead))
    found = billing_db.pix_years_to_remind(now.isoformat(), (now + timedelta(days=7)).isoformat(), 50)
    assert [row["user_id"] for row in found] == ([user["id"]] if picked else [])
    if picked:
        assert found[0]["email"] == "ana@example.com"


def test_pix_reminder_skips_reminded_older_and_non_pix_years(client):
    """**Validates: Requirements 2.16**"""
    from app import billing_db, db

    _headers, user = _auth(client)
    now = datetime.now(timezone.utc)
    window = (now.isoformat(), (now + timedelta(days=7)).isoformat(), 50)
    _pix_year_until(user["id"], now + timedelta(days=3))
    [row] = billing_db.pix_years_to_remind(*window)
    assert billing_db.mark_pix_reminded(row["id"], now.isoformat()) is True
    assert billing_db.mark_pix_reminded(row["id"], now.isoformat()) is False
    assert billing_db.pix_years_to_remind(*window) == []

    _headers, other = _auth(client, email="bia@example.com")
    _pix_year_until(other["id"], now + timedelta(days=3), session_id="cs_old")
    _pix_year_until(other["id"], now + timedelta(days=300), session_id="cs_new")
    assert billing_db.pix_years_to_remind(*window) == []

    _headers, third = _auth(client, email="carla@example.com")
    _pix_year_until(third["id"], now + timedelta(days=3), session_id="cs_carla")
    with db.connect() as conn:
        conn.execute("UPDATE users SET plus_status = 'active' WHERE id = ?", (third["id"],))
    assert billing_db.pix_years_to_remind(*window) == []


def test_plus_ending_email_escapes_the_name_and_links_to_the_plan_page():
    """**Validates: Requirements 2.16**"""
    from app.account_mail import plus_ending_email

    email = plus_ending_email(name="<Ana & Bia>", until="10 de janeiro de 2028", web="https://wishly.example")
    assert email.subject == "Seu Wishly Plus termina em 10 de janeiro de 2028"
    assert "&lt;Ana &amp; Bia&gt;" in email.html
    assert "<Ana & Bia>" not in email.html
    assert "10 de janeiro de 2028" in email.html
    assert 'href="https://wishly.example/plano"' in email.html
    assert "Continuar com o Wishly Plus" in email.html
    assert "10 de janeiro de 2028" in email.text
    assert "https://wishly.example/plano" in email.text


def test_check_prices_sends_one_pix_reminder_per_year(client, monkeypatch):
    """**Validates: Requirements 2.16**"""
    from outbox import mails

    monkeypatch.setenv("WISHLY_CRON_SECRET", "cron-secret-for-tests")
    cron = {"x-cron-secret": "cron-secret-for-tests"}
    now = datetime.now(timezone.utc)
    _headers, ana = _auth(client)
    _pix_year_until(ana["id"], now + timedelta(days=5), session_id="cs_ana")
    _headers, bia = _auth(client, email="bia@example.com")
    _pix_year_until(bia["id"], now + timedelta(days=10), session_id="cs_bia")

    first = client.post("/api/cron/check-prices", headers=cron)
    assert first.status_code == 200, first.text
    assert first.json() == {"checked": 0, "plus_reminders": 1}
    sent = mails(kind="plus_ending")
    assert [m["to"] for m in sent] == ["ana@example.com"]
    assert "https://wishly.example/plano" in sent[0]["text"]

    second = client.post("/api/cron/check-prices", headers=cron)
    assert second.json() == {"checked": 0, "plus_reminders": 0}
    assert len(mails(kind="plus_ending")) == 1


# --- Property 7: one reminder e-mail per Pix year ---

REMINDER_STATUSES = ("pix_year", "pix_year", "pix_year", "active", "trialing", "past_due", "canceled", None)


def _random_end(rng, now, low_days, high_days):
    """A moment `low_days..high_days` from now, sometimes on a whole second (isoformat then has no fraction)."""
    end = now + timedelta(days=rng.uniform(low_days, high_days))
    return end.replace(microsecond=0) if rng.random() < 0.3 else end


def _insert_pix_year(user_id, row_id, end):
    from app import db

    with db.connect() as conn:
        conn.execute(
            "INSERT INTO plus_pix_years (id, user_id, stripe_session_id, starts_at, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                row_id,
                user_id,
                f"cs_{row_id}",
                (end - timedelta(days=365)).isoformat(),
                end.isoformat(),
                end.isoformat(),
            ),
        )


def _reminder_state():
    """Every Pix year with its account's e-mail and status, read straight from the tables."""
    from app import db

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT p.id, p.user_id, p.expires_at, p.reminded_at, users.email, users.plus_status"
            " FROM plus_pix_years p JOIN users ON users.id = p.user_id"
        ).fetchall()
    return {row["id"]: dict(row) for row in rows}


def _expected_reminders(state, now):
    """The rule of Property 7, computed with datetimes: not reminded, the account's latest year,
    `plus_status = pix_year`, and an end in `(now, now + 7 days]`."""
    from app import billing_routes

    latest = {}
    for row in state.values():
        end = plans.parse_moment(row["expires_at"])
        assert end is not None
        latest[row["user_id"]] = max(latest.get(row["user_id"], end), end)
    until = now + timedelta(days=billing_routes.PIX_REMINDER_DAYS)
    return {
        row_id
        for row_id, row in state.items()
        if row["reminded_at"] is None
        and row["plus_status"] == plans.PIX_YEAR_STATUS
        and plans.parse_moment(row["expires_at"]) == latest[row["user_id"]]
        and now < plans.parse_moment(row["expires_at"]) <= until
    }


def test_pix_reminder_is_sent_once_per_pix_year(client, monkeypatch):
    """**Property 7: Bug Condition** - One reminder e-mail per Pix year.

    **Validates: Requirements 2.16**
    """
    from app import account_mail, billing_routes, db
    from app.auth import hash_password

    monkeypatch.setenv("WISHLY_CRON_SECRET", "cron-secret-for-tests")
    cron = {"x-cron-secret": "cron-secret-for-tests"}
    clock = _Clock(datetime.now(timezone.utc))

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.moment

    monkeypatch.setattr(billing_routes, "datetime", _Now)
    calls = []
    sender = {"rng": random.Random(0)}

    def fake_send(to, email, *, kind, user_id, idempotency_key):
        ok = sender["rng"].random() < 0.6
        calls.append({"to": to, "kind": kind, "user": user_id, "key": idempotency_key, "ok": ok})
        return ok

    monkeypatch.setattr(account_mail, "send_account_email", fake_send)
    password = hash_password("senha-forte")
    outcomes = set()

    for seed in range(100):
        rng = random.Random(seed)
        sender["rng"] = random.Random(seed + 10_000)
        clock.moment = datetime.now(timezone.utc)
        with db.connect() as conn:
            conn.execute("DELETE FROM plus_pix_years")
        users = []
        for number in range(rng.randint(1, 3)):
            user = db.register_user(f"lembrete{seed}_{number}@example.com", password)
            status = rng.choice(REMINDER_STATUSES)
            with db.connect() as conn:
                conn.execute("UPDATE users SET plus_status = ? WHERE id = ?", (status, user["id"]))
            # Distinct, increasing ends, as `add_pix_year` writes them.
            end = _random_end(rng, clock.moment, -3, 4)
            for year in range(rng.randint(1, 3)):
                _insert_pix_year(user["id"], f"r{seed}_{number}_{year}", end)
                end = _random_end(rng, end, 0.5, 12)
            users.append(user)

        successes = {}
        for run in range(rng.randint(1, 12)):
            if run:
                clock.moment += timedelta(days=rng.choice((0, 1, 1, 1, 2)), seconds=rng.randint(0, 3_600))
            if rng.random() < 0.15:
                user = rng.choice(users)
                with db.connect() as conn:
                    conn.execute(
                        "UPDATE users SET plus_status = ? WHERE id = ?", (rng.choice(REMINDER_STATUSES), user["id"])
                    )
            if rng.random() < 0.1:
                user = rng.choice(users)
                ends = [
                    plans.parse_moment(row["expires_at"])
                    for row in _reminder_state().values()
                    if row["user_id"] == user["id"]
                ]
                latest = max(end for end in ends if end is not None)
                _insert_pix_year(user["id"], f"r{seed}_extra{run}", _random_end(rng, latest, 0.5, 12))

            before = _reminder_state()
            wanted = _expected_reminders(before, clock.moment)
            calls.clear()
            answer = client.post("/api/cron/check-prices", headers=cron)
            after = _reminder_state()
            case = (seed, run, clock.moment.isoformat())
            assert answer.status_code == 200, (case, answer.text)

            tried = [call["key"].removeprefix("plus-ending/") for call in calls]
            # Only the latest Pix year of a `pix_year` account ending within 7 days is mailed, each once per run.
            assert sorted(tried) == sorted(wanted), (case, tried, wanted, before)
            for call in calls:
                row = before[call["key"].removeprefix("plus-ending/")]
                assert (call["kind"], call["user"], call["to"]) == ("plus_ending", row["user_id"], row["email"]), case

            delivered = {call["key"].removeprefix("plus-ending/") for call in calls if call["ok"]}
            outcomes.update(call["ok"] for call in calls)
            assert answer.json() == {"checked": 0, "plus_reminders": len(delivered)}, (case, answer.json())
            for row_id, row in after.items():
                previous = before[row_id]["reminded_at"] if row_id in before else None
                if previous is not None:
                    # A mark never changes once written.
                    assert row["reminded_at"] == previous, (case, row_id)
                elif row_id in delivered:
                    # Marked right after the true send.
                    assert row["reminded_at"] == clock.moment.isoformat(), (case, row_id)
                else:
                    # No true send, no mark: a failed send is tried again on the next run.
                    assert row["reminded_at"] is None, (case, row_id)
            for row_id in delivered:
                successes[row_id] = successes.get(row_id, 0) + 1
                assert successes[row_id] == 1, (case, row_id)
    # The generator reached both a delivered and a failed send.
    assert outcomes == {True, False}
