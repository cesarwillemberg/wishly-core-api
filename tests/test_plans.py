"""Plans: the free-plan limits, legacy accounts and Wishly Plus."""

from datetime import datetime, timedelta, timezone

import pytest

from app import plans

START = "2026-01-01T00:00:00+00:00"


def _user(**overrides):
    base = {
        "id": "u1",
        "email": "ana@example.com",
        "created_at": "2026-06-01T00:00:00+00:00",
        "plus_status": None,
        "plus_until": None,
        "plus_ended_at": None,
        "editable_lists": [],
    }
    base.update(overrides)
    return base


def _auth(client, email="ana@example.com", password="senha-forte"):
    from app import db
    from app.auth import hash_password

    db.register_user(email.strip().lower(), hash_password(password))
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


def _sql(statement, *params):
    from app import db

    with db.connect() as conn:
        conn.execute(statement, params)


def _make_legacy(user_id):
    _sql("UPDATE users SET created_at = ? WHERE id = ?", "2025-06-01T00:00:00+00:00", user_id)


def _give_plus(user_id, days=30):
    until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    _sql("UPDATE users SET plus_status = 'active', plus_until = ? WHERE id = ?", until, user_id)


@pytest.fixture()
def start(monkeypatch):
    monkeypatch.setenv("WISHLY_PLANS_START", START)


@pytest.fixture()
def shop(monkeypatch):
    """Items can be added without reaching a store."""
    from app.extractor import Extracted

    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    monkeypatch.setattr("app.main.extract_product", lambda url, **_: Extracted(status="failed", final_url=url))


def _add_item(client, headers, list_id, name="Caneca"):
    return client.post(
        f"/api/lists/{list_id}/items", json={"url": "https://loja.example/p", "name": name}, headers=headers
    )


# --- Pure rules ---


def test_nothing_is_limited_without_plans_start(monkeypatch):
    monkeypatch.delenv("WISHLY_PLANS_START", raising=False)
    user = _user()
    assert plans.enforced() is False
    assert plans.limits_for(user) == plans.UNLIMITED
    assert plans.is_legacy(user) is False
    assert plans.restricted(user) is False
    assert plans.plan_of(user) == "free"


def test_a_start_in_the_future_or_not_a_date_limits_nobody(monkeypatch):
    monkeypatch.setenv("WISHLY_PLANS_START", "2999-01-01T00:00:00+00:00")
    assert plans.enforced() is False
    monkeypatch.setenv("WISHLY_PLANS_START", "amanhã")
    assert plans.enforced() is False
    assert plans.plans_start() is None


def test_new_accounts_get_the_free_limits_and_become_restricted(start):
    user = _user()
    assert plans.enforced() is True
    assert plans.is_legacy(user) is False
    assert plans.limits_for(user) == plans.FREE
    assert plans.FREE.own_lists == 2 and plans.FREE.santa_people == 8
    assert plans.restricted(user) is True


def test_legacy_accounts_are_limited_but_never_restricted(start):
    user = _user(created_at="2025-12-31T23:59:59+00:00")
    assert plans.is_legacy(user) is True
    assert plans.limits_for(user) == plans.FREE
    assert plans.restricted(user) is False


def test_plus_lifts_every_limit_until_it_runs_out(start):
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)
    active = _user(plus_until="2026-07-04T00:00:00+00:00")
    assert plans.is_plus(active, now) and plans.plan_of(active, now) == "plus"
    assert plans.limits_for(active, now) == plans.UNLIMITED
    assert plans.restricted(active, now) is False
    lapsed = _user(plus_until="2026-06-30T00:00:00+00:00")
    assert plans.plan_of(lapsed, now) == "free"
    assert plans.limits_for(lapsed, now) == plans.FREE
    assert plans.restricted(lapsed, now) is True


def test_keep_editable_prefers_the_chosen_lists_then_the_oldest():
    ordered = ["a", "b", "c", "d"]
    assert plans.keep_editable(ordered, [], 2) == ["a", "b"]
    assert plans.keep_editable(ordered, ["d"], 2) == ["d", "a"]
    assert plans.keep_editable(ordered, ["d", "c", "b"], 2) == ["d", "c"]
    assert plans.keep_editable(ordered, ["gone", "c"], 2) == ["c", "a"]
    assert plans.within(None, 99) and plans.within(2, 1) and not plans.within(2, 2)


# --- Routes ---


def test_plan_route_reports_limits_and_usage(client, start):
    headers, user = _auth(client)
    assert user["plan"] == "free"
    plan = client.get("/api/me/plan", headers=headers)
    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert body["plan"] == "free" and body["enforced"] is True and body["legacy"] is False
    assert body["limits"] == {
        "own_lists": 2,
        "shared_lists": 1,
        "memberships": 1,
        "santa_groups": 1,
        "santa_people": 8,
    }
    assert body["usage"] == {"own_lists": 1, "shared_lists": 0, "memberships": 0, "santa_groups": 0}


def test_plan_route_without_plans_start_is_unlimited(client, monkeypatch):
    monkeypatch.delenv("WISHLY_PLANS_START", raising=False)
    headers, _user_row = _auth(client)
    body = client.get("/api/me/plan", headers=headers).json()
    assert body["enforced"] is False
    assert body["limits"]["own_lists"] is None and body["limits"]["santa_people"] == 100


def test_plus_shows_in_me_and_in_the_plan(client, start):
    headers, user = _auth(client)
    _give_plus(user["id"])
    assert client.get("/api/me", headers=headers).json()["plan"] == "plus"
    body = client.get("/api/me/plan", headers=headers).json()
    assert body["plan"] == "plus" and body["plus_status"] == "active"
    assert body["limits"]["own_lists"] is None


def test_usage_counts_shared_lists_memberships_and_live_santa_groups(client, start):
    owner, owner_user = _auth(client)
    guest, guest_user = _auth(client, "bia@example.com")
    first = client.get("/api/lists", headers=owner).json()["lists"][0]["id"]

    assert client.post(f"/api/lists/{first}/share", headers=owner).status_code == 200
    code = (
        client.post(f"/api/lists/{first}/invites/viewer", headers=owner).json()["invite_viewer_url"].rsplit("/", 1)[1]
    )
    assert client.post(f"/api/invites/{code}/accept", headers=guest).status_code == 200

    usage = client.get("/api/me/plan", headers=owner).json()["usage"]
    assert usage["shared_lists"] == 1 and usage["memberships"] == 0
    assert client.get("/api/me/plan", headers=guest).json()["usage"]["memberships"] == 1

    group = client.post(
        "/api/secret-santa/groups",
        json={"name": "Natal", "participants": ["Ana", "Bia", "Caio"], "exclusions": []},
        headers=owner,
    )
    assert group.status_code == 201, group.text
    assert client.get("/api/me/plan", headers=owner).json()["usage"]["santa_groups"] == 1
    # An event that already happened frees the slot.
    _sql("UPDATE santa_groups SET event_at = ? WHERE id = ?", "2026-01-02T00:00:00+00:00", group.json()["id"])
    assert client.get("/api/me/plan", headers=owner).json()["usage"]["santa_groups"] == 0
    assert owner_user["id"] != guest_user["id"]


def test_plan_route_is_published_and_other_routes_keep_their_schema():
    from app.main import app

    schema = app.openapi()
    plan = schema["paths"]["/api/me/plan"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert plan == {"$ref": "#/components/schemas/PlanResponse"}
    assert "plan" in schema["components"]["schemas"]["PublicUser"]["properties"]
    lists = schema["paths"]["/api/lists"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert lists == {}


# --- Own lists ---


def _new_list(client, headers, name="Outra"):
    return client.post("/api/lists", json={"name": name}, headers=headers)


def test_free_accounts_own_at_most_two_lists_counting_minha_lista(client, start):
    headers, _user_row = _auth(client)
    assert _new_list(client, headers, "Natal").status_code == 201
    refused = _new_list(client, headers, "Aniversário")
    assert refused.status_code == 402
    assert refused.json()["detail"] == "No plano grátis você pode ter até 2 listas. Conheça o Wishly Plus."
    assert len(client.get("/api/lists", headers=headers).json()["lists"]) == 2


def test_deleting_a_list_frees_the_slot(client, start):
    headers, _user_row = _auth(client)
    second = _new_list(client, headers).json()["id"]
    assert _new_list(client, headers).status_code == 402
    assert client.delete(f"/api/lists/{second}", headers=headers).status_code == 204
    assert _new_list(client, headers).status_code == 201


def test_a_bad_name_is_still_a_400_before_the_limit(client, start):
    headers, _user_row = _auth(client)
    _new_list(client, headers)
    assert _new_list(client, headers, "   ").status_code == 400


def test_legacy_accounts_keep_their_lists_but_create_no_more(client, start, shop, monkeypatch):
    monkeypatch.delenv("WISHLY_PLANS_START", raising=False)
    headers, user = _auth(client)
    ids = [_new_list(client, headers, f"Lista {n}").json()["id"] for n in range(4)]
    monkeypatch.setenv("WISHLY_PLANS_START", START)
    _make_legacy(user["id"])
    assert _new_list(client, headers).status_code == 402
    for list_id in ids:
        added = _add_item(client, headers, list_id)
        assert added.status_code == 201, added.text
        renamed = client.patch(f"/api/lists/{list_id}", json={"name": "Renomeada"}, headers=headers)
        assert renamed.status_code == 200


def test_no_list_limit_without_plans_start_or_with_plus(client, start, monkeypatch):
    headers, user = _auth(client)
    _give_plus(user["id"])
    for n in range(3):
        assert _new_list(client, headers, f"Plus {n}").status_code == 201
    monkeypatch.delenv("WISHLY_PLANS_START", raising=False)
    other, _other_user = _auth(client, "bia@example.com")
    for n in range(3):
        assert _new_list(client, other, f"Livre {n}").status_code == 201
