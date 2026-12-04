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
            amount = {"price_m": 1190, "price_y": 9190, "price_pl": 3190, "price_ps": 1690}.get(price)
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
