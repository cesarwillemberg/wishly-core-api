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
    _sql("UPDATE events SET starts_at = ? WHERE id = ?", "2026-01-02T00:00:00+00:00", group.json()["id"])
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


# --- Sharing and taking part ---


def _lists(client, headers):
    return client.get("/api/lists", headers=headers).json()["lists"]


def _invite_code(client, headers, list_id, role="viewer"):
    response = client.post(f"/api/lists/{list_id}/invites/{role}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()[f"invite_{role}_url"].rsplit("/", 1)[1]


def _two_lists(client, headers):
    first = _lists(client, headers)[0]["id"]
    second = _new_list(client, headers).json()["id"]
    return first, second


def test_free_accounts_share_one_list_in_any_way(client, start):
    headers, _user_row = _auth(client)
    first, second = _two_lists(client, headers)
    assert client.post(f"/api/lists/{first}/share", headers=headers).status_code == 200
    # More ways to share the same list are free.
    _invite_code(client, headers, first, "editor")
    assert client.post(f"/api/lists/{first}/share/regenerate", headers=headers).status_code == 200

    expected = "No plano grátis você pode compartilhar 1 lista. Pare de compartilhar a outra ou conheça o Wishly Plus."
    for method, path, body in (
        ("post", f"/api/lists/{second}/share", None),
        ("post", f"/api/lists/{second}/share/regenerate", None),
        ("post", f"/api/lists/{second}/invites/viewer", None),
        ("post", f"/api/lists/{second}/invites/editor/regenerate", None),
        ("post", f"/api/lists/{second}/email-invites", {"email": "nova@example.com", "role": "viewer"}),
    ):
        refused = client.request(method, path, json=body, headers=headers)
        assert refused.status_code == 402, (path, refused.text)
        assert refused.json()["detail"] == expected
    assert second not in {entry["id"] for entry in _lists(client, headers) if entry["share_path"]}


def test_unsharing_frees_the_slot(client, start):
    headers, _user_row = _auth(client)
    first, second = _two_lists(client, headers)
    client.post(f"/api/lists/{first}/share", headers=headers)
    _invite_code(client, headers, first)
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 402
    # Revoking stays allowed, and the list counts as shared until every way is gone.
    assert client.delete(f"/api/lists/{first}/share", headers=headers).status_code == 200
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 402
    assert client.delete(f"/api/lists/{first}/invites/viewer", headers=headers).status_code == 200
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 200


def test_a_member_or_a_pending_e_mail_invite_also_shares_the_list(client, start, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "_deliver_email_invite", lambda invite, *, list_name, token: None)
    headers, _user_row = _auth(client)
    _guest, _guest_user = _auth(client, "bia@example.com")
    first, second = _two_lists(client, headers)
    added = client.post(
        f"/api/lists/{first}/members", json={"email": "bia@example.com", "role": "viewer"}, headers=headers
    )
    assert added.status_code == 200, added.text
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 402

    other, _other_user = _auth(client, "caio@example.com")
    one, two = _two_lists(client, other)
    invited = client.post(
        f"/api/lists/{one}/email-invites", json={"email": "ninguem@example.com", "role": "viewer"}, headers=other
    )
    assert invited.status_code == 200, invited.text
    assert client.post(f"/api/lists/{two}/share", headers=other).status_code == 402


def test_free_accounts_join_one_list_of_someone_else(client, start):
    ana, _ana_user = _auth(client)
    bia, _bia_user = _auth(client, "bia@example.com")
    guest, _guest_user = _auth(client, "caio@example.com")
    ana_list = _lists(client, ana)[0]["id"]
    bia_list = _lists(client, bia)[0]["id"]
    ana_code = _invite_code(client, ana, ana_list, "viewer")
    bia_code = _invite_code(client, bia, bia_list, "editor")

    assert client.post(f"/api/invites/{ana_code}/accept", headers=guest).status_code == 200
    refused = client.post(f"/api/invites/{bia_code}/accept", headers=guest)
    assert refused.status_code == 402
    assert refused.json()["detail"].startswith("No plano grátis você pode participar de 1 lista de outra pessoa.")
    # Accepting the same list again, even with another role, is a role change and stays free.
    ana_editor = _invite_code(client, ana, ana_list, "editor")
    assert client.post(f"/api/invites/{ana_editor}/accept", headers=guest).json()["role"] == "editor"
    # Leaving frees the slot.
    assert client.post(f"/api/lists/{ana_list}/leave", headers=guest).status_code == 204
    assert client.post(f"/api/invites/{bia_code}/accept", headers=guest).status_code == 200


def test_owners_adding_a_full_account_get_a_409_about_that_person(client, start):
    ana, _ana_user = _auth(client)
    bia, _bia_user = _auth(client, "bia@example.com")
    _guest, _guest_user = _auth(client, "caio@example.com")
    ana_list = _lists(client, ana)[0]["id"]
    bia_list = _lists(client, bia)[0]["id"]
    body = {"email": "caio@example.com", "role": "viewer"}
    assert client.post(f"/api/lists/{ana_list}/members", json=body, headers=ana).status_code == 200
    for path in (f"/api/lists/{bia_list}/members", f"/api/lists/{bia_list}/email-invites"):
        refused = client.post(path, json=body, headers=bia)
        assert refused.status_code == 409, (path, refused.text)
        assert refused.json()["detail"].startswith("Essa pessoa já participa de outra lista no plano grátis.")
    # A role change for someone already in the list is not a new membership.
    again = client.post(f"/api/lists/{ana_list}/members", json={**body, "role": "editor"}, headers=ana)
    assert again.status_code == 200


def test_e_mail_invites_check_the_slot_of_who_accepts(client, start, monkeypatch):
    from app import main

    tokens = []
    monkeypatch.setattr(main, "_deliver_email_invite", lambda invite, *, list_name, token: tokens.append(token))
    ana, _ana_user = _auth(client)
    bia, _bia_user = _auth(client, "bia@example.com")
    ana_list = _lists(client, ana)[0]["id"]
    bia_list = _lists(client, bia)[0]["id"]
    body = {"email": "caio@example.com", "role": "viewer"}
    assert client.post(f"/api/lists/{ana_list}/email-invites", json=body, headers=ana).json()["kind"] == "invite"
    assert client.post(f"/api/lists/{bia_list}/email-invites", json=body, headers=bia).json()["kind"] == "invite"

    guest, _guest_user = _auth(client, "caio@example.com")
    assert client.post(f"/api/invites/{tokens[0]}/accept", headers=guest).status_code == 200
    assert client.post(f"/api/invites/{tokens[1]}/accept", headers=guest).status_code == 402
    # The first invite, already accepted, still answers as before.
    assert client.post(f"/api/invites/{tokens[0]}/accept", headers=guest).status_code == 200


def test_plus_and_no_plans_start_lift_the_sharing_limits(client, start, monkeypatch):
    headers, user = _auth(client)
    _give_plus(user["id"])
    first, second = _two_lists(client, headers)
    assert client.post(f"/api/lists/{first}/share", headers=headers).status_code == 200
    assert client.post(f"/api/lists/{second}/share", headers=headers).status_code == 200
    monkeypatch.delenv("WISHLY_PLANS_START", raising=False)
    other, _other_user = _auth(client, "bia@example.com")
    one = _lists(client, other)[0]["id"]
    two = _new_list(client, other).json()["id"]
    assert client.post(f"/api/lists/{one}/share", headers=other).status_code == 200
    assert client.post(f"/api/lists/{two}/share", headers=other).status_code == 200


# --- Secret Santa ---


def _group(client, headers, names, **extra):
    body = {"name": "Natal", "participants": names, "exclusions": [], **extra}
    return client.post("/api/secret-santa/groups", json=body, headers=headers)


NAMES = [f"Pessoa {n}" for n in range(1, 9)]


def test_free_organizers_run_one_live_group(client, start):
    headers, _user_row = _auth(client)
    first = _group(client, headers, NAMES[:3])
    assert first.status_code == 201, first.text
    refused = _group(client, headers, NAMES[:3])
    assert refused.status_code == 402
    assert refused.json()["detail"].startswith("No plano grátis você pode organizar 1 amigo secreto por vez.")
    # Deleting the group, or its event passing, frees the slot.
    assert client.delete(f"/api/secret-santa/groups/{first.json()['id']}", headers=headers).status_code == 204
    second = _group(client, headers, NAMES[:3])
    assert second.status_code == 201
    _sql("UPDATE events SET starts_at = ? WHERE id = ?", "2026-01-02T00:00:00+00:00", second.json()["id"])
    assert _group(client, headers, NAMES[:3]).status_code == 201


def test_free_groups_hold_eight_people_counting_the_organizer(client, start):
    headers, _user_row = _auth(client)
    nine = _group(client, headers, [*NAMES, "Nona"], organizer_index=0)
    assert nine.status_code == 402
    assert nine.json()["detail"] == "No plano grátis cada amigo secreto pode ter até 8 pessoas. Conheça o Wishly Plus."

    group = _group(client, headers, NAMES, organizer_index=0)
    assert group.status_code == 201, group.text
    group_id, slug = group.json()["id"], group.json()["slug"]
    added = client.post(f"/api/secret-santa/groups/{group_id}/participants", json={"name": "Nona"}, headers=headers)
    assert added.status_code == 402

    # Someone joining by the link never sees the plan: only that the group is full.
    assert client.get(f"/api/secret-santa/{slug}").json()["allow_self_join"] is False
    joined = client.post(f"/api/secret-santa/{slug}/join", json={"name": "Nona"})
    assert joined.status_code == 409
    assert joined.json()["detail"] == "O grupo está cheio. Avise o organizador."


def test_plus_organizers_have_no_group_limit_and_up_to_100_people(client, start):
    headers, user = _auth(client)
    _give_plus(user["id"])
    assert _group(client, headers, [*NAMES, "Nona"]).status_code == 201
    big = _group(client, headers, [*NAMES, "Nona"])
    assert big.status_code == 201
    added = client.post(
        f"/api/secret-santa/groups/{big.json()['id']}/participants", json={"name": "Décima"}, headers=headers
    )
    assert added.status_code == 201
    joined = client.post(f"/api/secret-santa/{big.json()['slug']}/join", json={"name": "Onze"})
    assert joined.status_code == 201


# --- Read-only after Plus ---


def _end_plus(user_id):
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    _sql("UPDATE users SET plus_status = 'canceled', plus_until = NULL, plus_ended_at = ? WHERE id = ?", past, user_id)


def _age_list(list_id, days):
    created = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    _sql("UPDATE lists SET created_at = ? WHERE id = ?", created, list_id)


@pytest.fixture()
def lapsed(client, start, shop):
    """An account that had Plus, made four lists with an item each, and then lost Plus."""
    headers, user = _auth(client)
    _give_plus(user["id"])
    first = _lists(client, headers)[0]["id"]
    ids = [first] + [_new_list(client, headers, f"Lista {n}").json()["id"] for n in range(1, 4)]
    for age, list_id in zip((40, 30, 20, 10), ids, strict=True):
        _age_list(list_id, age)
    items = [_add_item(client, headers, list_id).json()["id"] for list_id in ids]
    _end_plus(user["id"])
    return headers, user, ids, items


def test_after_plus_the_two_oldest_lists_stay_editable(client, lapsed):
    headers, _user_row, ids, items = lapsed
    writable = {entry["id"]: entry["writable"] for entry in _lists(client, headers)}
    assert writable == {ids[0]: True, ids[1]: True, ids[2]: False, ids[3]: False}
    assert _add_item(client, headers, ids[0]).status_code == 201
    refused = _add_item(client, headers, ids[2])
    assert refused.status_code == 402
    assert refused.json()["detail"] == "Esta lista está só para leitura no plano grátis. Conheça o Wishly Plus."
    for method, path, body in (
        ("patch", f"/api/items/{items[2]}", {"name": "Outro"}),
        ("post", f"/api/items/{items[2]}/refresh", None),
        ("post", f"/api/lists/{ids[2]}/categories", {"name": "Cozinha"}),
        ("patch", f"/api/lists/{ids[2]}", {"name": "Renomeada"}),
        ("patch", f"/api/lists/{ids[2]}/settings", {"budget": 100}),
    ):
        assert client.request(method, path, json=body, headers=headers).status_code == 402, path
    snapshot = client.get(f"/api/lists/{ids[2]}/items", headers=headers)
    assert snapshot.status_code == 200 and snapshot.json()["list"]["writable"] is False
    assert client.get("/api/me/plan", headers=headers).json()["editable_lists"] == ids[:2]


def test_a_read_only_list_can_still_be_emptied_unshared_and_deleted(client, lapsed):
    headers, _user_row, ids, items = lapsed
    assert client.delete(f"/api/items/{items[3]}", headers=headers).status_code == 204
    assert client.delete(f"/api/lists/{ids[3]}/share", headers=headers).status_code == 200
    assert client.delete(f"/api/lists/{ids[3]}", headers=headers).status_code == 204
    # With one list fewer, the third oldest is still past the two kept ones.
    assert _add_item(client, headers, ids[2]).status_code == 402
    assert client.delete(f"/api/lists/{ids[1]}", headers=headers).status_code == 204
    assert _add_item(client, headers, ids[2]).status_code == 201


def test_the_editable_lists_can_be_chosen(client, lapsed):
    headers, _user_row, ids, _items = lapsed
    chosen = client.put("/api/me/plan/editable-lists", json={"list_ids": [ids[3], ids[2]]}, headers=headers)
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["editable_lists"] == [ids[3], ids[2]]
    assert _add_item(client, headers, ids[3]).status_code == 201
    assert _add_item(client, headers, ids[0]).status_code == 402
    assert client.put("/api/me/plan/editable-lists", json={"list_ids": ids[:3]}, headers=headers).status_code == 400
    other, _other_user = _auth(client, "bia@example.com")
    foreign = _lists(client, other)[0]["id"]
    refused = client.put("/api/me/plan/editable-lists", json={"list_ids": [foreign]}, headers=headers)
    assert refused.status_code == 400


def test_legacy_accounts_never_become_read_only(client, lapsed):
    headers, user, ids, _items = lapsed
    _make_legacy(user["id"])
    assert all(entry["writable"] for entry in _lists(client, headers))
    assert _add_item(client, headers, ids[3]).status_code == 201


def test_a_member_past_the_free_membership_reads_the_other_lists(client, start, shop):
    ana, _ana_user = _auth(client)
    bia, _bia_user = _auth(client, "bia@example.com")
    guest, guest_user = _auth(client, "caio@example.com")
    _give_plus(guest_user["id"])
    ana_list = _lists(client, ana)[0]["id"]
    bia_list = _lists(client, bia)[0]["id"]
    for owner, list_id in ((ana, ana_list), (bia, bia_list)):
        code = _invite_code(client, owner, list_id, "editor")
        assert client.post(f"/api/invites/{code}/accept", headers=guest).status_code == 200
    _sql(
        "UPDATE list_members SET created_at = ? WHERE list_id = ? AND user_id = ?",
        "2026-02-01",
        ana_list,
        guest_user["id"],
    )
    _sql(
        "UPDATE list_members SET created_at = ? WHERE list_id = ? AND user_id = ?",
        "2026-03-01",
        bia_list,
        guest_user["id"],
    )
    _end_plus(guest_user["id"])
    assert _add_item(client, guest, ana_list).status_code == 201
    assert _add_item(client, guest, bia_list).status_code == 402
    # The owner of that list is not affected.
    assert _add_item(client, bia, bia_list).status_code == 201
    # Reserving and leaving stay open.
    assert client.post(f"/api/lists/{bia_list}/leave", headers=guest).status_code == 204


def _pix_year_runs_out(user_id):
    """Moves the account's Pix years, and the Plus they gave, to the past."""
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    _sql("UPDATE plus_pix_years SET expires_at = ? WHERE user_id = ?", past, user_id)
    _sql("UPDATE users SET plus_until = ? WHERE id = ?", past, user_id)


@pytest.fixture()
def pix_year(client, start, shop):
    """An account that paid a Pix year and made four lists with an item each."""
    from app import billing_db

    headers, user = _auth(client)
    assert billing_db.add_pix_year(user["id"], "cs_year", plans.PIX_YEAR_MONTHS) is True
    first = _lists(client, headers)[0]["id"]
    created = [_new_list(client, headers, f"Lista {n}") for n in range(1, 4)]
    assert all(response.status_code == 201 for response in created), [r.text for r in created]
    ids = [first] + [response.json()["id"] for response in created]
    for age, list_id in zip((40, 30, 20, 10), ids, strict=True):
        _age_list(list_id, age)
    for list_id in ids:
        assert _add_item(client, headers, list_id).status_code == 201
    return headers, user, ids


def test_pix_year_lifts_the_limits(client, pix_year):
    headers, user, ids = pix_year
    from app import db

    stored = db.get_user(user["id"])
    assert stored is not None and stored["plus_status"] == "pix_year"
    assert plans.is_plus(stored) and not plans.restricted(stored)
    body = client.get("/api/me/plan", headers=headers).json()
    assert body["plan"] == "plus"
    assert all(entry["writable"] for entry in _lists(client, headers))
    assert _add_item(client, headers, ids[3]).status_code == 201


def test_pix_year_ended_reads_like_a_cancelled_subscription(client, pix_year):
    headers, user, ids = pix_year
    from app import db

    _pix_year_runs_out(user["id"])
    stored = db.get_user(user["id"])
    assert stored is not None and plans.restricted(stored)
    assert client.get("/api/me/plan", headers=headers).json()["plan"] == "free"
    writable = {entry["id"]: entry["writable"] for entry in _lists(client, headers)}
    assert writable == {ids[0]: True, ids[1]: True, ids[2]: False, ids[3]: False}
    assert _add_item(client, headers, ids[2]).status_code == 402
    assert client.get("/api/me/plan", headers=headers).json()["editable_lists"] == ids[:2]


def test_pix_year_ended_legacy_is_never_read_only(client, pix_year):
    headers, user, ids = pix_year
    _pix_year_runs_out(user["id"])
    _make_legacy(user["id"])
    assert all(entry["writable"] for entry in _lists(client, headers))
    assert _add_item(client, headers, ids[3]).status_code == 201


def test_without_plans_start_nothing_is_read_only(client, lapsed, monkeypatch):
    headers, _user_row, ids, _items = lapsed
    monkeypatch.delenv("WISHLY_PLANS_START")
    assert all(entry["writable"] for entry in _lists(client, headers))
    assert _add_item(client, headers, ids[3]).status_code == 201
