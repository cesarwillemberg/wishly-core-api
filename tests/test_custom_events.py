import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import billing, custom_event_rules as rules


def _auth(client, email="ana@example.com", password="senha-forte"):
    from app import db
    from app.auth import hash_password

    db.register_user(email.strip().lower(), hash_password(password))
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


def _sql(sql, params=()):
    from app import db

    with db.connect() as conn:
        conn.execute(sql, params)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _plus(user_id, days=30):
    _sql(
        "UPDATE users SET plus_until = ? WHERE id = ?",
        (_iso(datetime.now(timezone.utc) + timedelta(days=days)), user_id),
    )


PIX = {"pix_key": "ana@example.com", "pix_name": "Ana Souza", "pix_city": "Porto Alegre"}


def _create(client, headers, **overrides):
    body = {"kind": "cha_de_bebe", "title": "Chá da Lia", "details": {"baby_name": "Lia", "baby_sex": "menina"}}
    body.update(overrides)
    response = client.post("/api/events", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _published(client, headers, user, **overrides):
    _plus(user["id"])
    return _create(client, headers, **overrides)


# --- Rules ---


@pytest.mark.parametrize(
    ("raw", "clean", "kind"),
    [
        ("529.982.247-25", "52998224725", "cpf"),
        ("11.222.333/0001-81", "11222333000181", "cnpj"),
        ("Ana@Example.com", "ana@example.com", "email"),
        ("(51) 99999-8888", "+5551999998888", "phone"),
        ("+55 51 99999-8888", "+5551999998888", "phone"),
        ("123e4567-e89b-42d3-a456-426614174000", "123e4567-e89b-42d3-a456-426614174000", "random"),
    ],
)
def test_pix_keys_are_cleaned_to_the_br_code_form(raw, clean, kind):
    assert rules.clean_pix_key(raw) == clean
    assert rules.pix_key_type(clean) == kind


@pytest.mark.parametrize("raw", ["123", "abc", "+1 555 1234", "123456789", "ana@", "12.345.678/0001-00"])
def test_bad_pix_keys_answer_in_portuguese(raw):
    with pytest.raises(ValueError, match="Confira a chave Pix"):
        rules.clean_pix_key(raw)


def test_retention_depends_on_the_state_and_the_date():
    created = "2026-12-01T00:00:00+00:00"
    assert rules.delete_after(published=False, starts_at=None, created_at=created, published_at=None).startswith(
        "2026-12-31"
    )
    assert rules.delete_after(
        published=True, starts_at="2027-01-10T15:00:00+00:00", created_at=created, published_at=created
    ).startswith("2027-07-09")
    assert rules.delete_after(published=True, starts_at=None, created_at=created, published_at=created).startswith(
        "2027-12-01"
    )


# --- Organizer ---


def test_without_plus_an_event_is_a_draft_nobody_else_can_open(client):
    headers, _ = _auth(client)
    event = _create(client, headers, starts_at=_iso(datetime.now(timezone.utc) + timedelta(days=20)))
    assert event["status"] == "draft"
    assert event["can_publish"] is False
    assert event["details"]["baby_name"] == "Lia"
    assert client.get(f"/api/event-pages/{event['slug']}").status_code == 404
    [summary] = client.get("/api/me/events", headers=headers).json()["events"]
    assert summary["kind"] == "cha_de_bebe"
    assert summary["kind_label"] == "Chá de bebê"
    assert summary["category"] == "cha_de_bebe"
    assert summary["role"] == "organizer"
    assert summary["status"] == "draft"
    published = client.post(f"/api/events/{event['id']}/publish", headers=headers)
    assert published.status_code == 402
    assert "passe de evento" in published.json()["detail"]
    other, _ = _auth(client, "bia@example.com")
    assert client.get(f"/api/events/{event['id']}", headers=other).status_code == 404


def test_legacy_accounts_also_need_plus_or_a_pass(client, monkeypatch):
    headers, _ = _auth(client)
    monkeypatch.setenv("WISHLY_PLANS_START", "2099-01-01T00:00:00+00:00")
    event = _create(client, headers)
    assert client.post(f"/api/events/{event['id']}/publish", headers=headers).status_code == 402


def test_with_plus_the_event_is_born_published(client):
    headers, user = _auth(client)
    event = _published(
        client, headers, user, kind="vaquinha", details={"goal_text": "Bike", "goal_cents": 50000}, **PIX
    )
    assert event["status"] == "published"
    assert event["pix"] == {"key": "ana@example.com", "key_type": "email", "name": "Ana Souza", "city": "Porto Alegre"}
    page = client.get(f"/api/event-pages/{event['slug']}").json()
    assert page["kind_label"] == "Vaquinha"
    assert page["details"]["goal_cents"] == 50000
    assert page["guests"] is None and page["messages"] is None and page["counts"] is None
    [summary] = client.get("/api/me/events", headers=headers).json()["events"]
    assert summary["detail"] == "R$ 0,00 de R$ 500,00"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"kind": "festa"}, "Escolha o tipo de evento."),
        ({"kind": "vaquinha", "details": {"goal_text": "Bike", "goal_cents": 100}}, "Informe a chave Pix"),
        ({"kind": "vaquinha", "details": {"goal_text": "Bike"}, **PIX}, "Informe a meta."),
        ({"kind": "aniversario", "details": {}}, "Informe quem faz aniversário."),
        ({"kind": "ajuda", "details": {"beneficiary": "Zé"}, **PIX}, "Conte o motivo"),
        ({"kind": "doacao", "details": {}}, "Diga qual é a causa."),
        ({"kind": "outro"}, "Diga que tipo de evento é este."),
        ({"kind": "cha_de_bebe", "details": {"baby_sex": "talvez"}}, "Escolha Menino, Menina ou Surpresa."),
        ({"kind": "outro", "custom_label": "Festa", "pix_key": "ana@example.com"}, "nome de quem recebe"),
        ({"kind": "outro", "custom_label": "Festa", "title": ""}, "Dê um nome ao evento."),
    ],
)
def test_each_kind_checks_its_own_fields(client, body, message):
    headers, _ = _auth(client)
    full = {"title": "Evento", **body}
    response = client.post("/api/events", json=full, headers=headers)
    assert response.status_code == 400, response.text
    assert message in response.json()["detail"]


def test_a_pass_paid_by_webhook_publishes_the_event(client, monkeypatch):
    from tests.test_billing import FakeStripe, _paid_pass, _send

    fake = FakeStripe()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_fake")
    monkeypatch.setenv("STRIPE_PRICE_PASS_EVENT", "price_pe")
    monkeypatch.setattr(billing, "transport", httpx.MockTransport(fake.handler))
    billing.clear_price_cache()
    headers, user = _auth(client)
    event = _create(client, headers, starts_at=_iso(datetime.now(timezone.utc) + timedelta(days=10)))
    started = client.post(
        "/api/billing/checkout", json={"kind": "pass_event", "target_id": event["id"], "method": "pix"}, headers=headers
    )
    assert started.status_code == 200, started.text
    [posted] = fake.posted("/checkout/sessions")
    assert posted["cancel_url"].endswith(f"/eventos/{event['id']}")
    session = _paid_pass(user["id"], event["id"], kind="pass_event", session_id="cs_event")
    assert (
        _send(client, {"id": "evt_e", "type": "checkout.session.completed", "data": {"object": session}}).status_code
        == 200
    )
    found = client.get(f"/api/events/{event['id']}", headers=headers).json()
    assert found["status"] == "published"
    assert found["writable"] is True
    assert found["pass_until"] == found["delete_after"]
    assert client.get(f"/api/event-pages/{event['slug']}").status_code == 200
    again = client.post("/api/billing/checkout", json={"kind": "pass_event", "target_id": event["id"]}, headers=headers)
    assert again.status_code == 409
    # A new date moves the pass with the event.
    moved = client.patch(
        f"/api/events/{event['id']}",
        json={"starts_at": _iso(datetime.now(timezone.utc) + timedelta(days=40))},
        headers=headers,
    ).json()
    assert moved["pass_until"] == moved["delete_after"]
    billing.clear_price_cache()


def test_after_plus_ends_the_event_is_read_only_but_answers_stay_open(client):
    headers, user = _auth(client)
    event = _published(client, headers, user)
    _sql(
        "UPDATE users SET plus_until = ? WHERE id = ?",
        (_iso(datetime.now(timezone.utc) - timedelta(days=1)), user["id"]),
    )
    found = client.get(f"/api/events/{event['id']}", headers=headers).json()
    assert found["writable"] is False
    response = client.patch(f"/api/events/{event['id']}", json={"title": "Outro nome"}, headers=headers)
    assert response.status_code == 402
    assert client.patch(f"/api/events/{event['id']}", json={"email_digest": False}, headers=headers).status_code == 200
    assert (
        client.post(f"/api/event-pages/{event['slug']}/guests", json={"name": "Bia", "answer": "going"}).status_code
        == 201
    )
    assert client.post(f"/api/events/{event['id']}/close", headers=headers).status_code == 200
    assert client.delete(f"/api/events/{event['id']}", headers=headers).status_code == 204
    assert client.get(f"/api/event-pages/{event['slug']}").status_code == 404


def test_new_list_respects_the_free_limit_but_linking_still_works(client, monkeypatch):
    monkeypatch.setenv("WISHLY_PLANS_START", "2026-01-01T00:00:00+00:00")
    headers, _ = _auth(client)
    client.post("/api/lists", json={"name": "Casa"}, headers=headers)
    lists = client.get("/api/lists", headers=headers).json()["lists"]
    assert len(lists) == 2
    refused = client.post(
        "/api/events",
        json={"kind": "outro", "custom_label": "Festa", "title": "Festa", "new_list": True},
        headers=headers,
    )
    assert refused.status_code == 402
    event = _create(client, headers, list_id=lists[0]["id"])
    assert event["list"]["id"] == lists[0]["id"]
    assert client.post(f"/api/events/{event['id']}/list/new", headers=headers).status_code == 402
    other, _ = _auth(client, "bia@example.com")
    foreign = client.get("/api/lists", headers=other).json()["lists"][0]["id"]
    linked = client.put(f"/api/events/{event['id']}/list", json={"list_id": foreign}, headers=headers)
    assert linked.status_code == 404


def test_new_list_is_created_with_the_event_name(client):
    headers, _ = _auth(client)
    event = _create(client, headers, new_list=True)
    assert event["list"]["name"] == "Chá da Lia"
    assert event["list"]["item_count"] == 0


# --- Guests ---


def test_a_guest_answers_without_an_account_and_comes_back_with_the_token(client):
    from app import db

    headers, user = _auth(client)
    event = _published(client, headers, user)
    slug = event["slug"]
    answer = client.post(
        f"/api/event-pages/{slug}/guests", json={"name": "Bia", "answer": "going", "message": "Parabéns!"}
    )
    assert answer.status_code == 201, answer.text
    token = answer.json()["token"]
    assert token and answer.json()["guest"]["via_account"] is False
    me = client.get(f"/api/event-pages/{slug}/me", headers={"X-Guest-Token": token}).json()
    assert me["answer"] == "going" and me["message"] == "Parabéns!"
    assert client.get(f"/api/event-pages/{slug}/me", headers={"X-Guest-Token": "x" * 20}).status_code == 403
    changed = client.patch(f"/api/event-pages/{slug}/me", json={"answer": "maybe"}, headers={"X-Guest-Token": token})
    assert changed.json()["answer"] == "maybe"
    duplicate = client.post(f"/api/event-pages/{slug}/guests", json={"name": " bia ", "answer": "going"})
    assert duplicate.status_code == 409
    # The organizer sees everyone; the public page shows nobody until a switch is on.
    found = client.get(f"/api/events/{event['id']}", headers=headers).json()
    assert found["counts"] == {"going": 0, "maybe": 1, "not_going": 0}
    assert [guest["name"] for guest in found["guests"]] == ["Bia"]
    public = client.get(f"/api/event-pages/{slug}").json()
    assert public["guests"] is None and public["messages"] is None
    assert "token" not in json.dumps(public)
    client.patch(f"/api/events/{event['id']}", json={"show_guests": True, "show_messages": True}, headers=headers)
    public = client.get(f"/api/event-pages/{slug}").json()
    assert public["guests"] == [{"name": "Bia", "answer": "maybe"}]
    assert public["messages"][0]["message"] == "Parabéns!"
    # The bell: one notice for the answer and one for the message, then one for the change.
    bodies = [n["body"] for n in db.notifications_for(user["id"])]
    assert "Bia confirmou presença em Chá da Lia." in bodies
    assert "Bia deixou um recado em Chá da Lia." in bodies
    assert "Bia respondeu “Talvez” em Chá da Lia." in bodies
    assert all(n["event_id"] == event["id"] for n in db.notifications_for(user["id"]))
    # The organizer removes the message, then the guest leaves.
    guest_id = found["guests"][0]["id"]
    cleared = client.delete(f"/api/events/{event['id']}/guests/{guest_id}/message", headers=headers).json()
    assert cleared["guests"][0]["message"] is None
    assert client.delete(f"/api/event-pages/{slug}/me", headers={"X-Guest-Token": token}).status_code == 204
    assert client.get(f"/api/event-pages/{slug}/me", headers={"X-Guest-Token": token}).status_code == 403


def test_a_guest_with_an_account_sees_the_event_in_my_events(client):
    headers, user = _auth(client)
    event = _published(client, headers, user)
    guest_headers, _ = _auth(client, "bia@example.com")
    answer = client.post(
        f"/api/event-pages/{event['slug']}/guests", json={"name": "Bia", "answer": "going"}, headers=guest_headers
    )
    assert answer.status_code == 201
    assert answer.json()["token"] is None and answer.json()["guest"]["via_account"] is True
    again = client.post(
        f"/api/event-pages/{event['slug']}/guests", json={"name": "Outra", "answer": "going"}, headers=guest_headers
    )
    assert again.status_code == 409
    me = client.get(f"/api/event-pages/{event['slug']}/me", headers=guest_headers)
    assert me.json()["name"] == "Bia"
    [summary] = client.get("/api/me/events", headers=guest_headers).json()["events"]
    assert summary["role"] == "participant"
    assert summary["status_label"] == "Você vai"
    assert summary["public_id"] == event["slug"]
    own = client.post(
        f"/api/event-pages/{event['slug']}/guests", json={"name": "Ana", "answer": "going"}, headers=headers
    )
    assert own.status_code == 409


def test_a_token_is_traded_for_the_account(client):
    headers, user = _auth(client)
    event = _published(client, headers, user)
    token = client.post(f"/api/event-pages/{event['slug']}/guests", json={"name": "Bia", "answer": "going"}).json()[
        "token"
    ]
    guest_headers, _ = _auth(client, "bia@example.com")
    tied = client.post(
        f"/api/event-pages/{event['slug']}/me/account", json={"guest_token": token}, headers=guest_headers
    )
    assert tied.status_code == 200 and tied.json()["via_account"] is True
    assert client.get(f"/api/event-pages/{event['slug']}/me", headers={"X-Guest-Token": token}).status_code == 403
    assert client.get(f"/api/event-pages/{event['slug']}/me", headers=guest_headers).status_code == 200


def test_a_closed_event_takes_no_new_answers(client):
    headers, user = _auth(client)
    event = _published(client, headers, user)
    token = client.post(f"/api/event-pages/{event['slug']}/guests", json={"name": "Bia", "answer": "going"}).json()[
        "token"
    ]
    closed = client.post(f"/api/events/{event['id']}/close", headers=headers).json()
    assert closed["status"] == "closed"
    assert client.get(f"/api/event-pages/{event['slug']}").json()["closed"] is True
    late = client.post(f"/api/event-pages/{event['slug']}/guests", json={"name": "Caio", "answer": "going"})
    assert late.status_code == 409
    assert (
        client.patch(
            f"/api/event-pages/{event['slug']}/me", json={"answer": "maybe"}, headers={"X-Guest-Token": token}
        ).status_code
        == 409
    )
    reopened = client.post(f"/api/events/{event['id']}/reopen", headers=headers).json()
    assert reopened["status"] == "published"


def test_items_of_the_linked_list_are_reserved_on_the_event_page(client, monkeypatch):
    from app.extractor import Extracted

    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    monkeypatch.setattr("app.main.extract_product", lambda url, **_: Extracted(status="failed", final_url=url))
    headers, user = _auth(client)
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Carrinho", "url": "https://loja.example/carrinho"},
        headers=headers,
    )
    assert item.status_code in (200, 201), item.text
    item_id = item.json()["id"]
    event = _published(client, headers, user, list_id=list_id)
    page = client.get(f"/api/event-pages/{event['slug']}").json()
    assert [entry["id"] for entry in page["list"]["items"]] == [item_id]
    reserved = client.post(f"/api/event-pages/{event['slug']}/items/{item_id}/reservation", json={"name": "Bia"})
    assert reserved.status_code == 200, reserved.text
    claim = reserved.json()["claim_token"]
    assert client.post(f"/api/event-pages/{event['slug']}/items/{item_id}/reservation", json={}).status_code == 409
    mine = client.get(f"/api/event-pages/{event['slug']}", headers={"X-Claims": f"{item_id}:{claim}"}).json()
    assert mine["list"]["items"][0]["mine"] is True and mine["list"]["items"][0]["reserved"] is True
    assert (
        client.delete(
            f"/api/event-pages/{event['slug']}/items/{item_id}/reservation", headers={"X-Claim-Token": "nope"}
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/event-pages/{event['slug']}/items/{item_id}/reservation", headers={"X-Claim-Token": claim}
        ).status_code
        == 204
    )
    assert client.get(f"/api/event-pages/{event['slug']}/items/other/image").status_code == 404


# --- Daily crons ---


def test_the_daily_summary_goes_once_and_its_link_turns_it_off(client, monkeypatch, tmp_path):
    from app.email_links import event_digest_signature

    monkeypatch.setenv("WISHLY_CRON_SECRET", "cron-secret")
    monkeypatch.setenv("PUBLIC_SHORT_BASE", "https://api.wishly.example")
    headers, user = _auth(client)
    event = _published(client, headers, user)
    cron = {"X-Cron-Secret": "cron-secret"}
    assert client.post("/api/cron/event-digest", headers=cron).json() == {"sent": 0}
    client.post(f"/api/event-pages/{event['slug']}/guests", json={"name": "Bia", "answer": "going", "message": "Oba"})
    assert client.post("/api/cron/event-digest", headers=cron).json() == {"sent": 1}
    assert client.post("/api/cron/event-digest", headers=cron).json() == {"sent": 0}
    [mail] = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (tmp_path / "outbox").glob("*.json")
        if "event-digest" in path.read_text(encoding="utf-8")
    ]
    assert mail["subject"] == "Novidades em Chá da Lia"
    assert "Bia: Vou" in mail["text"]
    query = f"e={event['id']}&sig={event_digest_signature(event['id'])}"
    assert client.get(f"/api/email/event-digest/unsubscribe?{query}").status_code == 200
    assert client.get(f"/api/events/{event['id']}", headers=headers).json()["email_digest"] is True
    assert client.post(f"/api/email/event-digest/unsubscribe?{query}").status_code == 200
    assert client.get(f"/api/events/{event['id']}", headers=headers).json()["email_digest"] is False
    assert client.post(f"/api/email/event-digest/unsubscribe?e={event['id']}&sig=bad").status_code == 404
    assert client.post("/api/cron/event-digest", headers={"X-Cron-Secret": "wrong"}).status_code == 401


def test_cleanup_deletes_old_drafts_and_expired_events(client, monkeypatch):
    monkeypatch.setenv("WISHLY_CRON_SECRET", "cron-secret")
    headers, _ = _auth(client)
    old = _create(client, headers)
    fresh = _create(client, headers, title="Outro chá")
    _sql(
        "UPDATE events SET delete_after = ? WHERE id = ?",
        (_iso(datetime.now(timezone.utc) - timedelta(hours=1)), old["id"]),
    )
    assert client.get(f"/api/events/{old['id']}", headers=headers).status_code == 404
    assert client.post("/api/cron/events-cleanup", headers={"X-Cron-Secret": "cron-secret"}).json() == {"deleted": 1}
    assert client.get(f"/api/events/{fresh['id']}", headers=headers).status_code == 200
