import hashlib
import logging
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from typing import TypeVar

import pytest
from fastapi.testclient import TestClient

from app.extractor import Extracted

_T = TypeVar("_T")


def _ok(url="https://www.kabum.com.br/produto/1"):
    return Extracted(
        image_url="https://images.kabum.com.br/p.jpg",
        price=6196.39,
        currency="BRL",
        title="PS5",
        status="ok",
        message=None,
        image_source="json-ld",
        price_source="json-ld",
        http_status=200,
        final_url=url,
    )


def _found(value: _T | None) -> _T:
    """Narrow a lookup that must have found something, so the failure reads as a failed assert."""
    assert value is not None
    return value


def _saved(client, headers, list_id, item_id):
    listed = client.get(f"/api/lists/{list_id}/items", headers=headers).json()
    for item in listed["items"]:
        if item["id"] == item_id:
            return item
    raise AssertionError(item_id)


def _auth(client, email="ana@example.com", password="senha-forte"):
    """A confirmed account made straight in the database, then signed in. The real sign-up has its own tests."""
    from app import db
    from app.auth import hash_password

    db.register_user(email.strip().lower(), hash_password(password))
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    return {"Authorization": f"Bearer {token}"}, response.json()["user"]


def test_health_reports_sqlite_and_allows_pages_origin(client):
    response = client.get("/api/health", headers={"Origin": "https://cesarwillemberg.github.io"})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "database": "sqlite"}
    assert response.headers["access-control-allow-origin"] == "https://cesarwillemberg.github.io"


def test_invite_response_models_are_exposed_in_openapi():
    from app.main import app

    schema = app.openapi()
    components = schema["components"]["schemas"]
    preview_response = schema["paths"]["/api/invites/{token}/preview"]["get"]["responses"]["200"]
    assert preview_response["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/InvitePreview"}
    preview = components["InvitePreview"]["properties"]
    assert set(preview) == {"kind", "list_id", "list_name", "role", "expires_at"}
    assert preview["kind"]["enum"] == ["link", "email"]
    assert preview["expires_at"]["anyOf"] == [{"type": "string"}, {"type": "null"}]

    email_invites = schema["paths"]["/api/lists/{list_id}/email-invites"]
    creation_response = email_invites["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert {variant["$ref"].rsplit("/", 1)[-1] for variant in creation_response["oneOf"]} == {
        "EmailInviteMemberResult",
        "EmailInviteCreatedResult",
    }
    invite_schema = components["EmailInvite"]["properties"]
    assert set(invite_schema) == {"id", "email", "role", "expires_at", "status", "created_at"}
    assert email_invites["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EmailInviteListResponse"
    }
    resend = schema["paths"]["/api/lists/{list_id}/email-invites/{invite_id}/resend"]["post"]
    assert resend["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EmailInviteResendResponse"
    }


def test_register_login_and_reject_bad_password(client):
    headers, user = _auth(client)
    assert user["email"] == "ana@example.com"
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["id"] == user["id"]
    bad = client.post("/api/auth/login", json={"email": "ana@example.com", "password": "errada-demais"})
    assert bad.status_code == 401
    # A client that still sends only e-mail and password (the old app, the extension) is told where to sign up.
    short = client.post("/api/auth/register", json={"email": "Ana@example.com", "password": "senha-forte"})
    assert short.status_code == 400
    assert short.json()["detail"] == "Para criar uma conta, use o site do Wishly."
    assert client.get("/api/lists").status_code == 401


def test_lists_items_are_private_to_the_owner(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    ana, _user = _auth(client, "ana@example.com")
    bia, _user = _auth(client, "bia@example.com")
    created = client.post("/api/lists", json={"name": "Natal"}, headers=ana)
    assert created.status_code == 201
    list_id = created.json()["id"]
    renamed = client.patch(f"/api/lists/{list_id}", json={"name": "Natal 2026"}, headers=ana)
    assert renamed.json()["name"] == "Natal 2026"
    assert client.get(f"/api/lists/{list_id}/items", headers=bia).status_code == 404

    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110"},
        headers=ana,
    )
    assert item.status_code == 201
    body = item.json()
    assert body["status"] == "pending"
    assert body["store"] == "KaBuM!"
    body = _saved(client, ana, list_id, body["id"])
    assert body["price"] == 6196.39
    assert body["status"] == "ok"
    listed = client.get(f"/api/lists/{list_id}/items", headers=ana).json()
    assert listed["totals"] == [{"currency": "BRL", "amount": 6196.39}]
    assert client.delete(f"/api/lists/{list_id}", headers=bia).status_code == 404
    assert client.delete(f"/api/lists/{list_id}", headers=ana).status_code == 204


def test_share_link_is_read_only_and_can_be_revoked(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client)
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110"},
        headers=headers,
    ).json()
    hidden = client.get("/api/share/nao-existe")
    assert hidden.status_code == 404

    shared = client.post(f"/api/lists/{list_id}/share", headers=headers).json()
    token = shared["share_token"]
    code = shared["short_code"]
    assert len(code) == 7
    assert shared["share_path"] == f"/l/{code}"
    assert shared["short_url"].endswith(f"/s/{code}")
    public = client.get(f"/api/share/{token}")
    assert public.status_code == 200
    by_code = client.get(f"/api/share/{code}")
    assert by_code.status_code == 200
    page = client.get(f"/s/{code}")
    assert page.status_code == 200
    assert "og:title" in page.text
    assert "og:description" in page.text
    assert f"#/l/{code}" in page.text
    assert client.get(f"/s/{token}").status_code == 200
    assert public.status_code == 200
    assert public.json()["items"][0]["name"] == "PS5"
    assert public.json()["items"][0]["reserved_label"] is None
    assert (
        client.post(
            f"/api/lists/{list_id}/items",
            json={"name": "Outro", "url": "https://www.kabum.com.br/produto/1"},
            headers={"Authorization": "Bearer guest"},
        ).status_code
        == 401
    )

    claim = client.post(f"/api/share/{token}/items/{item['id']}/reservation", json={"name": "Marina"})
    assert claim.status_code == 200
    claim_token = claim.json()["claim_token"]
    again = client.post(f"/api/share/{token}/items/{item['id']}/reservation", json={"name": "Outra"})
    assert again.status_code == 409
    seen = client.get(f"/api/share/{token}", headers={"X-Claims": f"{item['id']}:{claim_token}"}).json()
    assert seen["items"][0]["reserved_by_me"] is True
    assert seen["items"][0]["reserved_label"] == "Marina"
    stranger = client.get(f"/api/share/{token}").json()
    assert stranger["items"][0]["reserved"] is True
    assert stranger["items"][0]["reserved_label"] is None
    owner = client.get(f"/api/lists/{list_id}/items", headers=headers).json()
    assert owner["items"][0]["reserved"] is False
    shown = client.patch(f"/api/lists/{list_id}/settings", json={"show_reservations": True}, headers=headers)
    assert shown.status_code == 200
    revealed = client.get(f"/api/lists/{list_id}/items", headers=headers).json()
    assert revealed["items"][0]["reserved_label"] == "Marina"

    cleared = client.delete(
        f"/api/share/{token}/items/{item['id']}/reservation",
        headers={"X-Claim-Token": claim_token},
    )
    assert cleared.status_code == 204

    regenerated = client.post(f"/api/lists/{list_id}/share/regenerate", headers=headers).json()
    assert regenerated["share_token"] != token
    assert regenerated["short_code"] != code
    assert client.get(f"/api/share/{token}").status_code == 404
    assert client.get(f"/s/{code}").status_code == 404
    assert client.get(f"/s/{regenerated['short_code']}").status_code == 200
    revoked = client.delete(f"/api/lists/{list_id}/share", headers=headers).json()
    assert revoked["share_token"] is None
    assert revoked["short_code"] is None
    assert client.get(f"/api/share/{regenerated['share_token']}").status_code == 404
    assert client.get(f"/s/{regenerated['short_code']}").status_code == 404


def test_short_code_skips_collisions(client, monkeypatch):
    headers, _user = _auth(client, "codes@example.com")
    lists = client.get("/api/lists", headers=headers).json()["lists"]
    other = client.post("/api/lists", json={"name": "Outra"}, headers=headers).json()
    first = client.post(f"/api/lists/{lists[0]['id']}/share", headers=headers).json()
    taken = first["short_code"]
    calls = {"n": 0}

    def fake_code():
        calls["n"] += 1
        return taken if calls["n"] == 1 else "Zz99abc"

    monkeypatch.setattr("app.main.new_short_code", fake_code)
    second = client.post(f"/api/lists/{other['id']}/share", headers=headers).json()
    assert second["short_code"] == "Zz99abc"
    assert calls["n"] >= 2


def test_categories_belong_to_a_list_and_delete_clears_items(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client, "casa@example.com")
    other, _user = _auth(client, "vizinho@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    sala = client.post(f"/api/lists/{list_id}/categories", json={"name": "Sala"}, headers=headers)
    cozinha = client.post(f"/api/lists/{list_id}/categories", json={"name": "Cozinha"}, headers=headers)
    assert sala.status_code == 201
    sala_id = sala.json()["id"]
    cozinha_id = cozinha.json()["id"]
    assert sala.json()["position"] == 0
    assert cozinha.json()["position"] == 1
    lamp = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Luminária", "url": "https://www.kabum.com.br/produto/1", "category_id": sala_id},
        headers=headers,
    )
    assert lamp.status_code == 201
    assert lamp.json()["category_id"] == sala_id
    loose = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Cabo", "url": "https://www.kabum.com.br/produto/2"},
        headers=headers,
    )
    assert loose.json()["category_id"] is None
    ordered = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"ids": [cozinha_id, sala_id]},
        headers=headers,
    )
    assert [item["id"] for item in ordered.json()["categories"]] == [cozinha_id, sala_id]
    renamed = client.patch(f"/api/categories/{sala_id}", json={"name": "Sala de estar"}, headers=headers)
    assert renamed.json()["name"] == "Sala de estar"
    assert client.delete(f"/api/categories/{sala_id}", headers=other).status_code == 404
    assert client.delete(f"/api/categories/{sala_id}", headers=headers).status_code == 204
    items = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"]
    assert all(item["category_id"] is None for item in items)
    public = client.post(f"/api/lists/{list_id}/share", headers=headers).json()
    shared = client.get(f"/api/share/{public['short_code']}").json()
    assert "categories" in shared


def _category(client, headers, list_id, name, parent_id=None):
    body = {"name": name} if parent_id is None else {"name": name, "parent_id": parent_id}
    response = client.post(f"/api/lists/{list_id}/categories", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_subcategories_nest_under_a_parent_of_the_same_list(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client, "pc@example.com")
    other, _user = _auth(client, "outro@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    other_list = client.get("/api/lists", headers=other).json()["lists"][0]["id"]
    perifericos = _category(client, headers, list_id, "Periféricos")
    assert perifericos["parent_id"] is None
    mouse = _category(client, headers, list_id, "Mouse", perifericos["id"])
    assert mouse["parent_id"] == perifericos["id"]
    foreign = _category(client, other, other_list, "Alheia")
    wrong = client.post(
        f"/api/lists/{list_id}/categories",
        json={"name": "X", "parent_id": foreign["id"]},
        headers=headers,
    )
    assert wrong.status_code == 400
    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Mouse gamer", "url": "https://www.kabum.com.br/produto/2", "category_id": mouse["id"]},
        headers=headers,
    )
    assert item.status_code == 201
    loose = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Kit", "url": "https://www.kabum.com.br/produto/3", "category_id": perifericos["id"]},
        headers=headers,
    )
    assert loose.json()["category_id"] == perifericos["id"]
    listed = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["categories"]
    assert {category["name"]: category["parent_id"] for category in listed} == {
        "Periféricos": None,
        "Mouse": perifericos["id"],
    }
    public = client.post(f"/api/lists/{list_id}/share", headers=headers).json()
    shared = client.get(f"/api/share/{public['short_code']}").json()["categories"]
    assert {category["name"]: category["parent_id"] for category in shared}["Mouse"] == perifericos["id"]


def test_moving_a_category_rejects_cycles_depth_and_other_lists(client):
    headers, _user = _auth(client, "arvore@example.com")
    other, _user = _auth(client, "estranho@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    chain = [_category(client, headers, list_id, "Nível 1")]
    for level in range(2, 6):
        chain.append(_category(client, headers, list_id, f"Nível {level}", chain[-1]["id"]))
    too_deep = client.post(
        f"/api/lists/{list_id}/categories",
        json={"name": "Nível 6", "parent_id": chain[-1]["id"]},
        headers=headers,
    )
    assert too_deep.status_code == 400
    assert "5 níveis" in too_deep.json()["detail"]

    top = chain[0]["id"]
    assert client.patch(f"/api/categories/{top}", json={"parent_id": top}, headers=headers).status_code == 400
    assert (
        client.patch(f"/api/categories/{top}", json={"parent_id": chain[2]["id"]}, headers=headers).status_code == 400
    )

    side = _category(client, headers, list_id, "Lado")
    child = _category(client, headers, list_id, "Filho", side["id"])
    deep = client.patch(f"/api/categories/{side['id']}", json={"parent_id": chain[3]["id"]}, headers=headers)
    assert deep.status_code == 400
    moved = client.patch(f"/api/categories/{side['id']}", json={"parent_id": chain[2]["id"]}, headers=headers)
    assert moved.status_code == 200
    assert moved.json()["parent_id"] == chain[2]["id"]
    assert moved.json()["name"] == "Lado"
    renamed = client.patch(f"/api/categories/{child['id']}", json={"name": "Neto"}, headers=headers)
    assert renamed.json()["name"] == "Neto"
    assert renamed.json()["parent_id"] == side["id"]
    root = client.patch(f"/api/categories/{side['id']}", json={"parent_id": None, "name": "Raiz"}, headers=headers)
    assert root.json()["parent_id"] is None
    assert root.json()["name"] == "Raiz"
    assert client.patch(f"/api/categories/{side['id']}", json={}, headers=headers).status_code == 400

    other_list = client.get("/api/lists", headers=other).json()["lists"][0]["id"]
    foreign = _category(client, other, other_list, "Alheia")
    assert (
        client.patch(f"/api/categories/{side['id']}", json={"parent_id": foreign["id"]}, headers=headers).status_code
        == 400
    )
    assert client.patch(f"/api/categories/{side['id']}", json={"name": "X"}, headers=other).status_code == 404


def test_deleting_a_category_moves_subcategories_to_its_parent(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client, "apaga@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    perifericos = _category(client, headers, list_id, "Periféricos")
    teclado = _category(client, headers, list_id, "Teclado", perifericos["id"])
    mouse = _category(client, headers, list_id, "Mouse", perifericos["id"])
    gamer = _category(client, headers, list_id, "Gamer", mouse["id"])
    sem_fio = _category(client, headers, list_id, "Sem fio", mouse["id"])
    in_mouse = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Mouse", "url": "https://www.kabum.com.br/produto/4", "category_id": mouse["id"]},
        headers=headers,
    ).json()
    in_gamer = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "G Pro", "url": "https://www.kabum.com.br/produto/5", "category_id": gamer["id"]},
        headers=headers,
    ).json()

    assert client.delete(f"/api/categories/{mouse['id']}", headers=headers).status_code == 204
    board = client.get(f"/api/lists/{list_id}/items", headers=headers).json()
    by_id = {category["id"]: category for category in board["categories"]}
    assert mouse["id"] not in by_id
    assert by_id[gamer["id"]]["parent_id"] == perifericos["id"]
    assert by_id[sem_fio["id"]]["parent_id"] == perifericos["id"]
    siblings = sorted(
        (category for category in board["categories"] if category["parent_id"] == perifericos["id"]),
        key=lambda category: (category["position"], category["created_at"]),
    )
    assert [category["id"] for category in siblings] == [teclado["id"], gamer["id"], sem_fio["id"]]
    items = {item["id"]: item for item in board["items"]}
    assert items[in_mouse["id"]]["category_id"] is None
    assert items[in_gamer["id"]]["category_id"] == gamer["id"]

    assert client.delete(f"/api/categories/{perifericos['id']}", headers=headers).status_code == 204
    after = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["categories"]
    assert {category["id"]: category["parent_id"] for category in after} == {
        teclado["id"]: None,
        gamer["id"]: None,
        sem_fio["id"]: None,
    }


def test_reordering_one_level_keeps_the_other_levels(client):
    headers, _user = _auth(client, "ordem@example.com")
    viewer, _user = _auth(client, "olha@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    casa = _category(client, headers, list_id, "Casa")
    pc = _category(client, headers, list_id, "PC")
    mouse = _category(client, headers, list_id, "Mouse", pc["id"])
    teclado = _category(client, headers, list_id, "Teclado", pc["id"])
    monitor = _category(client, headers, list_id, "Monitor", pc["id"])

    def level(categories, parent_id):
        found = [category for category in categories if category["parent_id"] == parent_id]
        found.sort(key=lambda category: (category["position"], category["created_at"]))
        return [category["id"] for category in found]

    ordered = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"parent_id": pc["id"], "ids": [monitor["id"], mouse["id"], teclado["id"]]},
        headers=headers,
    )
    assert ordered.status_code == 200
    assert level(ordered.json()["categories"], pc["id"]) == [monitor["id"], mouse["id"], teclado["id"]]
    assert level(ordered.json()["categories"], None) == [casa["id"], pc["id"]]

    roots = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"parent_id": None, "ids": [pc["id"], casa["id"]]},
        headers=headers,
    )
    assert level(roots.json()["categories"], None) == [pc["id"], casa["id"]]
    assert level(roots.json()["categories"], pc["id"]) == [monitor["id"], mouse["id"], teclado["id"]]

    partial = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"parent_id": pc["id"], "ids": [monitor["id"], mouse["id"]]},
        headers=headers,
    )
    assert partial.status_code == 400
    mixed = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"parent_id": None, "ids": [pc["id"], casa["id"], mouse["id"]]},
        headers=headers,
    )
    assert mixed.status_code == 400

    legacy = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"ids": [casa["id"], teclado["id"], pc["id"], mouse["id"], monitor["id"]]},
        headers=headers,
    )
    assert legacy.status_code == 200
    assert level(legacy.json()["categories"], None) == [casa["id"], pc["id"]]
    assert level(legacy.json()["categories"], pc["id"]) == [teclado["id"], mouse["id"], monitor["id"]]

    client.post(f"/api/lists/{list_id}/members", json={"email": "olha@example.com", "role": "viewer"}, headers=headers)
    blocked = client.post(
        f"/api/lists/{list_id}/categories/reorder",
        json={"parent_id": None, "ids": [pc["id"], casa["id"]]},
        headers=viewer,
    )
    assert blocked.status_code == 403
    assert (
        client.post(
            f"/api/lists/{list_id}/categories",
            json={"name": "X", "parent_id": pc["id"]},
            headers=viewer,
        ).status_code
        == 403
    )


def test_well_known_links(client, monkeypatch):
    monkeypatch.setenv("ANDROID_PACKAGE", "com.wishly.app")
    monkeypatch.setenv("ANDROID_SHA256_FINGERPRINTS", "AA:BB, CC:DD")
    monkeypatch.setenv("IOS_APP_ID", "TEAMID.com.wishly.app")
    asset = client.get("/.well-known/assetlinks.json")
    assert asset.status_code == 200
    body = asset.json()
    assert body[0]["target"]["package_name"] == "com.wishly.app"
    assert body[0]["target"]["sha256_cert_fingerprints"] == ["AA:BB", "CC:DD"]
    apple = client.get("/.well-known/apple-app-site-association")
    assert apple.status_code == 200
    assert apple.json()["applinks"]["details"][0]["paths"] == ["/s/*", "/c/*"]
    assert apple.json()["applinks"]["details"][0]["appID"] == "TEAMID.com.wishly.app"


def test_refresh_keeps_previous_when_fetch_fails(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client)
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110"},
        headers=headers,
    ).json()
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(status="failed", message="A loja não respondeu.", final_url=url),
    )
    refreshed = client.post(f"/api/items/{item['id']}/refresh", headers=headers)
    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "pending"
    settled = _saved(client, headers, list_id, item["id"])
    assert settled["price"] == 6196.39
    assert settled["status"] == "failed"
    assert "Mantivemos" not in (settled["message"] or "")
    assert settled["message"] == "Não consegui atualizar agora. Edite o preço ou toque em Tentar de novo."
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            status="failed",
            message="Essa loja bloqueia a busca automática; edite o preço manualmente",
            scrape_error="blocked",
            final_url=url,
        ),
    )
    blocked = client.post(f"/api/items/{item['id']}/refresh", headers=headers)
    assert blocked.status_code == 200
    kept = _saved(client, headers, list_id, item["id"])
    assert kept["price"] == 6196.39
    assert kept["status"] == "failed"
    assert kept["message"] == "A loja bloqueou a busca automática. Edite o preço ou toque em Tentar de novo."
    assert "Mantivemos" not in kept["message"]


def test_rate_limit_blocks_repeated_login(client):
    from app.limit import auth_limiter

    auth_limiter.limit = 2
    auth_limiter.reset()
    try:
        from app import db
        from app.auth import hash_password

        db.register_user("limite@example.com", hash_password("senha-forte"))
        payload = {"email": "limite@example.com", "password": "senha-forte"}
        assert client.post("/api/auth/login", json=payload).status_code == 200
        assert client.post("/api/auth/login", json=payload).status_code == 200
        blocked = client.post("/api/auth/login", json=payload)
        assert blocked.status_code == 429
        assert "minuto" in blocked.json()["detail"]
    finally:
        auth_limiter.limit = 10000
        auth_limiter.reset()


def test_rate_limit_uses_forwarded_ip_only_with_secret(client, monkeypatch, caplog):
    from app.limit import auth_limiter

    monkeypatch.setenv("WISHLY_BFF_SECRET", "segredo-do-bff-123456")
    auth_limiter.limit = 1
    auth_limiter.reset()
    try:
        payload = {"email": "ninguem@example.com", "password": "senha-forte"}
        signed = {"x-wishly-proxy-secret": "segredo-do-bff-123456"}
        first = client.post("/api/auth/login", json=payload, headers={**signed, "x-wishly-client-ip": "203.0.113.5"})
        other = client.post("/api/auth/login", json=payload, headers={**signed, "x-wishly-client-ip": "203.0.113.6"})
        again = client.post("/api/auth/login", json=payload, headers={**signed, "x-wishly-client-ip": "203.0.113.5"})
        assert (first.status_code, other.status_code, again.status_code) == (401, 401, 429)
        assert any("source=bff ip=203.0.113.5" in m for m in caplog.messages)
        # Wrong secret or bad address: the header is ignored and everyone shares the proxy bucket.
        auth_limiter.reset()
        forged = {"x-wishly-proxy-secret": "errado-errado-errado", "x-wishly-client-ip": "198.51.100.1"}
        assert client.post("/api/auth/login", json=payload, headers=forged).status_code == 401
        forged["x-wishly-client-ip"] = "198.51.100.2"
        assert client.post("/api/auth/login", json=payload, headers=forged).status_code == 429
        assert not any("198.51.100" in m for m in caplog.messages)
        assert any("reason=secret-mismatch" in m for m in caplog.messages)
    finally:
        auth_limiter.limit = 10000
        auth_limiter.reset()


def test_scraper_rejects_private_and_non_http(client):
    headers, _user = _auth(client, "rede@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    for url in (
        "file:///etc/passwd",
        "ftp://example.com/a",
        "http://127.0.0.1/x",
        "http://10.1.1.1/x",
        "http://169.254.1.1/x",
    ):
        response = client.post(f"/api/lists/{list_id}/items", json={"name": "Local", "url": url}, headers=headers)
        assert response.status_code == 400, url


def test_private_url_is_not_saved(client):
    headers, _user = _auth(client)
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    response = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Local", "url": "http://127.0.0.1/admin"},
        headers=headers,
    )
    assert response.status_code == 400
    assert client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"] == []


def test_first_user_adopts_legacy_items(tmp_path, monkeypatch):
    db_file = tmp_path / "old.db"
    monkeypatch.setenv("QUERO_DB", str(db_file))
    raw = sqlite3.connect(db_file)
    raw.execute(
        """
        CREATE TABLE items (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, image_url TEXT,
          price REAL, currency TEXT, store TEXT, status TEXT NOT NULL, message TEXT,
          image_source TEXT, price_source TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
        """
    )
    raw.execute(
        "INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy-1",
            "Kindle",
            "https://www.amazon.com.br/dp/x",
            None,
            None,
            None,
            "Amazon",
            "failed",
            "bloqueado",
            None,
            None,
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    raw.commit()
    raw.close()

    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        first, _user = _auth(client, "primeiro@example.com")
        lists = client.get("/api/lists", headers=first).json()["lists"]
        assert lists[0]["name"] == "Minha lista"
        items = client.get(f"/api/lists/{lists[0]['id']}/items", headers=first).json()["items"]
        assert [item["name"] for item in items] == ["Kindle"]
        second, _user = _auth(client, "segundo@example.com")
        second_lists = client.get("/api/lists", headers=second).json()["lists"]
        second_items = client.get(f"/api/lists/{second_lists[0]['id']}/items", headers=second).json()["items"]
        assert second_items == []


def test_purchased_splits_totals_and_viewers_cannot_toggle(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    ana, _ana = _auth(client, "dona@example.com")
    editor, _editor = _auth(client, "edita@example.com")
    viewer, _viewer = _auth(client, "olha@example.com")
    list_id = client.get("/api/lists", headers=ana).json()["lists"][0]["id"]
    assert (
        client.post(
            f"/api/lists/{list_id}/members",
            json={"email": "edita@example.com", "role": "editor"},
            headers=ana,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/lists/{list_id}/members",
            json={"email": "olha@example.com", "role": "viewer"},
            headers=ana,
        ).status_code
        == 200
    )
    first = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/1"},
        headers=ana,
    )
    assert first.status_code == 201
    assert first.json()["purchased"] is False
    second = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Echo", "url": "https://www.kabum.com.br/produto/2"},
        headers=editor,
    ).json()
    marked = client.patch(f"/api/items/{first.json()['id']}", json={"purchased": True}, headers=editor)
    assert marked.status_code == 200
    assert marked.json()["purchased"] is True
    assert marked.json()["purchased_at"]
    assert marked.json()["purchased_by_label"] == "Edita"
    assert (
        client.patch(f"/api/items/{first.json()['id']}", json={"purchased": False}, headers=viewer).status_code == 403
    )
    listed = client.get(f"/api/lists/{list_id}/items", headers=viewer).json()
    assert listed["items"][0]["purchased"] is True or any(item["purchased"] for item in listed["items"])
    assert listed["totals"] == [{"currency": "BRL", "amount": 6196.39}]
    assert listed["purchased_totals"] == [{"currency": "BRL", "amount": 6196.39}]
    shared = client.post(f"/api/lists/{list_id}/share", headers=ana).json()
    public = client.get(f"/api/share/{shared['short_code']}").json()
    bought = next(item for item in public["items"] if item["name"] == "PS5")
    assert bought["purchased"] is True
    assert public["purchased_totals"] == [{"currency": "BRL", "amount": 6196.39}]
    cleared = client.patch(f"/api/items/{first.json()['id']}", json={"purchased": False}, headers=ana)
    assert cleared.json()["purchased"] is False
    assert cleared.json()["purchased_by_label"] is None
    assert second["id"]


def test_existing_lists_gain_an_owner_membership(tmp_path, monkeypatch):
    db_file = tmp_path / "existing.db"
    monkeypatch.setenv("QUERO_DB", str(db_file))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from app import db as database

    root = Path(database.__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database.sqlalchemy_url())
    command.upgrade(cfg, "003_categories")
    raw = sqlite3.connect(db_file)
    raw.execute(
        "INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
        ("user-1", "ana@example.com", "hash", "2026-01-01T00:00:00+00:00"),
    )
    raw.execute(
        "INSERT INTO lists (id, user_id, name, share_token, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("list-1", "user-1", "Natal", None, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    )
    raw.commit()
    raw.close()
    command.upgrade(cfg, "head")
    raw = sqlite3.connect(db_file)
    row = raw.execute("SELECT user_id, role FROM list_members WHERE list_id = ?", ("list-1",)).fetchone()
    raw.close()
    assert row == ("user-1", "owner")


def test_email_invites_migration_and_active_uniqueness(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from app import db as database

    db_file = tmp_path / "email-invites.db"
    monkeypatch.setenv("WISHLY_DB", str(db_file))
    monkeypatch.delenv("QUERO_DB", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    root = Path(database.__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database.sqlalchemy_url())
    command.upgrade(cfg, "009_profile")
    command.upgrade(cfg, "head")

    raw = sqlite3.connect(db_file)
    columns = {row[1] for row in raw.execute("PRAGMA table_info(email_invites)")}
    assert columns == {
        "id",
        "list_id",
        "email",
        "role",
        "token_digest",
        "expires_at",
        "status",
        "created_at",
        "updated_at",
        "accepted_by",
        "accepted_at",
    }
    indexes = {row[1]: row[2] for row in raw.execute("PRAGMA index_list(email_invites)")}
    assert indexes["uq_email_invites_list_email_active"] == 1
    assert indexes["uq_email_invites_token_digest"] == 1
    active_index = raw.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
        ("uq_email_invites_list_email_active",),
    ).fetchone()[0]
    assert "WHERE status IN ('pending', 'failed')" in active_index

    raw.execute(
        """
        INSERT INTO email_invites
            (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("invite-1", "list-1", "ana@example.com", "editor", "digest-1", "2030-01-01", "pending", "now", "now"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            """
            INSERT INTO email_invites
                (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "invite-2",
                "list-1",
                "ana@example.com",
                "viewer",
                "digest-2",
                "2030-01-01",
                "failed",
                "now",
                "now",
            ),
        )
    raw.execute("UPDATE email_invites SET status = 'accepted' WHERE id = ?", ("invite-1",))
    raw.execute(
        """
        INSERT INTO email_invites
            (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("invite-2", "list-1", "ana@example.com", "viewer", "digest-2", "2030-01-01", "pending", "now", "now"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            """
            INSERT INTO email_invites
                (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "invite-3",
                "list-2",
                "bia@example.com",
                "viewer",
                "digest-2",
                "2030-01-01",
                "pending",
                "now",
                "now",
            ),
        )
    raw.rollback()
    raw.close()


def test_db_email_invite_rotation_and_status_transitions(tmp_path, monkeypatch):
    from datetime import timedelta

    from app import db as database

    monkeypatch.setenv("WISHLY_DB", str(tmp_path / "email-invite-ops.db"))
    monkeypatch.delenv("QUERO_DB", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    database.migrate()

    owner = database.register_user("owner@example.com", "hash")
    invitee = database.register_user("invitee@example.com", "hash")
    other_user = database.register_user("other@example.com", "hash")
    list_id = database.lists_for_user(owner["id"])[0]["id"]
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    created = database.upsert_email_invite(list_id, "invitee@example.com", "editor", "digest-1", future)
    assert created["email"] == "invitee@example.com"
    assert "token_digest" not in created
    with database.connect() as conn:
        stored = conn.execute("SELECT token_digest FROM email_invites WHERE id = ?", (created["id"],)).fetchone()
        assert stored["token_digest"] == "digest-1"

    rotated = database.upsert_email_invite(list_id, "invitee@example.com", "viewer", "digest-2", future)
    assert rotated["id"] == created["id"]
    assert rotated["role"] == "viewer"
    assert database.get_email_invite_by_digest("digest-1") is None
    assert _found(database.get_email_invite_by_digest("digest-2"))["id"] == created["id"]
    assert "token_digest" not in database.list_email_invites(list_id)[0]
    rotated_again = database.rotate_email_invite(list_id, created["id"], "digest-rotation", future)
    assert _found(rotated_again)["id"] == created["id"]
    assert database.get_email_invite_by_digest("digest-2") is None
    assert _found(database.get_email_invite_by_digest("digest-rotation"))["id"] == created["id"]

    with database.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM email_invites WHERE list_id = ? AND email = ?",
                (list_id, "invitee@example.com"),
            ).fetchone()["n"]
            == 1
        )

    unregistered = database.upsert_email_invite(
        list_id, "unregistered@example.com", "editor", "digest-unregistered", future
    )
    with pytest.raises(ValueError):
        database.set_email_invite_status(unregistered["id"], "accepted", accepted_by=other_user["id"])
    with pytest.raises(ValueError):
        database.set_email_invite_status(unregistered["id"], "not-a-status")
    assert _found(database.get_email_invite_by_digest("digest-unregistered"))["status"] == "pending"
    assert all(member["user_id"] != other_user["id"] for member in database.list_members(list_id))

    assert database.accept_email_invite(created["id"], invitee["id"]) is True
    assert database.accept_email_invite(created["id"], invitee["id"]) is True
    assert database.accept_email_invite(created["id"], other_user["id"]) is False
    assert database.list_members(list_id)[-1]["user_id"] == invitee["id"]
    with database.connect() as conn:
        accepted = conn.execute(
            "SELECT status, accepted_by, accepted_at FROM email_invites WHERE id = ?",
            (created["id"],),
        ).fetchone()
        assert accepted["status"] == "accepted"
        assert accepted["accepted_by"] == invitee["id"]
        assert accepted["accepted_at"]

    cancelled = database.upsert_email_invite(list_id, "cancel@example.com", "editor", "digest-3", future)
    assert database.set_email_invite_status(cancelled["id"], "failed") is True
    assert database.cancel_pending_email_invite(list_id, "cancel@example.com") is True
    assert database.cancel_pending_email_invite(list_id, "cancel@example.com") is False
    assert database.set_email_invite_status(cancelled["id"], "pending") is False
    replacement = database.upsert_email_invite(list_id, "cancel@example.com", "viewer", "digest-4", future)
    assert replacement["id"] != cancelled["id"]

    with database.connect() as conn:
        conn.execute(
            """
            INSERT INTO email_invites
                (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "expiring-invite",
                list_id,
                "expire@example.com",
                "editor",
                "digest-5",
                past,
                "pending",
                past,
                past,
            ),
        )
    expiring = database.upsert_email_invite(list_id, "expire@example.com", "viewer", "digest-6", future)
    assert expiring["id"] != "expiring-invite"
    assert database.get_email_invite_by_digest("digest-5") is None
    with database.connect() as conn:
        assert (
            conn.execute("SELECT status FROM email_invites WHERE id = ?", ("expiring-invite",)).fetchone()["status"]
            == "expired"
        )
    assert database.accept_email_invite(expiring["id"], other_user["id"]) is False
    assert database.get_email_invite_by_digest("digest-6") is not None

    with database.connect() as conn:
        conn.execute(
            """
            INSERT INTO email_invites
                (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "expired-on-list",
                list_id,
                "listed-expired@example.com",
                "viewer",
                "digest-7",
                past,
                "pending",
                past,
                past,
            ),
        )
        conn.execute(
            """
            INSERT INTO email_invites
                (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "expired-on-accept",
                list_id,
                "invitee@example.com",
                "viewer",
                "digest-8",
                past,
                "pending",
                past,
                past,
            ),
        )
    assert database.accept_email_invite("expired-on-accept", invitee["id"]) is False
    with database.connect() as conn:
        assert (
            conn.execute("SELECT status FROM email_invites WHERE id = ?", ("expired-on-accept",)).fetchone()["status"]
            == "expired"
        )
    listed_invites = database.list_email_invites(list_id)
    assert next(invite for invite in listed_invites if invite["id"] == "expired-on-list")["status"] == "expired"


def test_collaboration_roles_invites_and_viewer_cannot_write(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    ana, _ana = _auth(client, "ana@example.com")
    bia, bia_user = _auth(client, "bia@example.com")
    caio, _caio = _auth(client, "caio@example.com")
    list_id = client.get("/api/lists", headers=ana).json()["lists"][0]["id"]
    assert client.get("/api/lists", headers=ana).json()["lists"][0]["role"] == "owner"
    assert client.get("/api/lists", headers=ana).json()["lists"][0]["collaborative"] is False

    missing = client.post(
        f"/api/lists/{list_id}/members",
        json={"email": "ninguem@example.com", "role": "editor"},
        headers=ana,
    )
    assert missing.status_code == 404
    assert "link de convite" in missing.json()["detail"]

    added = client.post(
        f"/api/lists/{list_id}/members",
        json={"email": "bia@example.com", "role": "editor"},
        headers=ana,
    )
    assert added.status_code == 200
    assert {member["email"]: member["role"] for member in added.json()["members"]}["bia@example.com"] == "editor"
    assert (
        client.post(
            f"/api/lists/{list_id}/members",
            json={"email": "bia@example.com", "role": "editor"},
            headers=bia,
        ).status_code
        == 403
    )

    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/1"},
        headers=bia,
    )
    assert item.status_code == 201
    assert item.json()["added_by_label"] == "Bia"
    assert client.post(f"/api/lists/{list_id}/categories", json={"name": "Sala"}, headers=bia).status_code == 201
    assert client.delete(f"/api/lists/{list_id}", headers=bia).status_code == 403
    assert client.post(f"/api/lists/{list_id}/share", headers=bia).status_code == 403
    assert client.patch(f"/api/lists/{list_id}", json={"name": "Outra"}, headers=bia).status_code == 403

    stranger = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "X", "url": "https://www.kabum.com.br/produto/9"},
        headers=caio,
    )
    assert stranger.status_code == 404
    assert client.get(f"/api/lists/{list_id}/items", headers=caio).status_code == 404

    viewed = client.post(
        f"/api/lists/{list_id}/members",
        json={"email": "caio@example.com", "role": "viewer"},
        headers=ana,
    )
    assert viewed.status_code == 200
    listed = client.get("/api/lists", headers=caio).json()["lists"]
    assert listed[0]["id"] == list_id
    assert listed[0]["role"] == "viewer"
    assert listed[0]["collaborative"] is True
    assert listed[0]["share_token"] is None
    assert any(member["user_id"] == bia_user["id"] for member in listed[0]["members"])
    seen = client.get(f"/api/lists/{list_id}/items", headers=caio)
    assert seen.status_code == 200
    assert seen.json()["categories"]
    assert seen.json()["totals"]
    assert (
        client.post(
            f"/api/lists/{list_id}/items",
            json={"name": "Nope", "url": "https://www.kabum.com.br/produto/3"},
            headers=caio,
        ).status_code
        == 403
    )
    assert client.patch(f"/api/items/{item.json()['id']}", json={"name": "Mudou"}, headers=caio).status_code == 403
    assert client.delete(f"/api/items/{item.json()['id']}", headers=caio).status_code == 403
    category_id = seen.json()["categories"][0]["id"]
    assert client.delete(f"/api/categories/{category_id}", headers=caio).status_code == 403

    reserved = client.post(f"/api/items/{item.json()['id']}/reservation", json={"name": ""}, headers=caio)
    assert reserved.status_code == 200
    assert reserved.json()["reserved_by_me"] is True
    assert client.delete(f"/api/items/{item.json()['id']}/reservation", headers=bia).status_code == 204

    member_id = next(member["user_id"] for member in viewed.json()["members"] if member["email"] == "caio@example.com")
    promoted = client.patch(
        f"/api/lists/{list_id}/members/{member_id}",
        json={"role": "editor"},
        headers=ana,
    )
    assert promoted.status_code == 200
    assert (
        client.post(
            f"/api/lists/{list_id}/items",
            json={"name": "Agora", "url": "https://www.kabum.com.br/produto/4"},
            headers=caio,
        ).status_code
        == 201
    )
    demoted = client.patch(
        f"/api/lists/{list_id}/members/{member_id}",
        json={"role": "viewer"},
        headers=ana,
    )
    assert demoted.status_code == 200
    owner_id = next(member["user_id"] for member in demoted.json()["members"] if member["role"] == "owner")
    assert (
        client.patch(
            f"/api/lists/{list_id}/members/{owner_id}",
            json={"role": "viewer"},
            headers=ana,
        ).status_code
        == 404
    )

    editor_link = client.post(f"/api/lists/{list_id}/invites/editor", headers=ana).json()
    viewer_link = client.post(f"/api/lists/{list_id}/invites/viewer", headers=ana).json()
    editor_code = editor_link["invite_editor_url"].rstrip("/").split("/")[-1]
    viewer_code = viewer_link["invite_viewer_url"].rstrip("/").split("/")[-1]
    assert editor_code != viewer_code
    assert len(editor_code) == 7
    page = client.get(f"/c/{editor_code}")
    assert page.status_code == 200
    assert "og:title" in page.text
    assert f"#/c/{editor_code}" in page.text
    assert "pode editar" in page.text
    view_page = client.get(f"/c/{viewer_code}")
    assert "só pode ver" in view_page.text

    dina, _dina = _auth(client, "dina@example.com")
    preview = client.get(f"/api/invites/{editor_code}", headers=dina)
    assert preview.json()["role"] == "editor"
    accepted = client.post(f"/api/invites/{editor_code}/accept", headers=dina)
    assert accepted.status_code == 200
    assert accepted.json()["role"] == "editor"
    assert client.get(f"/api/lists/{list_id}/items", headers=dina).status_code == 200

    regenerated = client.post(f"/api/lists/{list_id}/invites/editor/regenerate", headers=ana).json()
    new_editor = regenerated["invite_editor_url"].rstrip("/").split("/")[-1]
    assert new_editor != editor_code
    assert regenerated["invite_viewer_url"].endswith(viewer_code)
    assert client.get(f"/c/{editor_code}").status_code == 404
    assert client.post(f"/api/invites/{editor_code}/accept", headers=dina).status_code == 404
    disabled = client.delete(f"/api/lists/{list_id}/invites/viewer", headers=ana).json()
    assert disabled["invite_viewer_url"] is None
    assert client.get(f"/c/{viewer_code}").status_code == 404
    assert client.post(f"/api/lists/{list_id}/invites/editor/regenerate", headers=bia).status_code == 403

    assert client.post(f"/api/lists/{list_id}/leave", headers=ana).status_code == 400
    assert client.delete(f"/api/lists/{list_id}/members/{member_id}", headers=bia).status_code == 403
    removed = client.delete(f"/api/lists/{list_id}/members/{member_id}", headers=ana)
    assert removed.status_code == 200
    assert client.get(f"/api/lists/{list_id}/items", headers=caio).status_code == 404
    assert client.post(f"/api/lists/{list_id}/leave", headers=bia).status_code == 204
    assert client.get(f"/api/lists/{list_id}/items", headers=bia).status_code == 404
    assert client.get(f"/api/lists/{list_id}/items", headers=ana).status_code == 200


def test_email_invite_existing_account_and_normalized_duplicate(client):
    from app import db

    ana, ana_user = _auth(client, "ana@example.com")
    bia, bia_user = _auth(client, "bia@example.com")
    list_id = client.get("/api/lists", headers=ana).json()["lists"][0]["id"]

    pending = db.upsert_email_invite(
        list_id,
        "bia@example.com",
        "viewer",
        "old-token-digest",
        "2099-01-01T00:00:00+00:00",
    )
    assert pending["status"] == "pending"
    added = client.post(
        f"/api/lists/{list_id}/email-invites",
        json={"email": "  BIA@Example.com  ", "role": "editor"},
        headers=ana,
    )
    assert added.status_code == 200
    assert added.json()["kind"] == "member"
    assert {member["email"]: member["role"] for member in added.json()["members"]}["bia@example.com"] == "editor"
    assert db.list_email_invites(list_id)[0]["status"] == "cancelled"
    assert db.get_email_invite_by_digest("old-token-digest") is None

    duplicate = client.post(
        f"/api/lists/{list_id}/members",
        json={"email": " BIA@example.COM ", "role": "viewer"},
        headers=ana,
    )
    assert duplicate.status_code == 200
    assert {member["email"]: member["role"] for member in duplicate.json()["members"]}["bia@example.com"] == "viewer"
    assert len([member for member in db.list_members(list_id) if member["user_id"] == bia_user["id"]]) == 1
    assert client.get(f"/api/lists/{list_id}/email-invites", headers=bia).status_code == 403

    assert (
        client.post(
            f"/api/lists/{list_id}/email-invites",
            json={"email": ana_user["email"], "role": "viewer"},
            headers=ana,
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/lists/{list_id}/email-invites",
            json={"email": "unknown@example.com", "role": "owner"},
            headers=ana,
        ).status_code
        == 400
    )


def test_email_invite_lifecycle_and_email_bound_acceptance(client, monkeypatch):
    import httpx

    from app import db

    sent = []

    def fake_post(url, *, headers, json, timeout):
        sent.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return httpx.Response(200, json={"id": "resend-message-id"})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("RESEND_API_KEY", "test-resend-key")
    monkeypatch.setenv("WISHLY_EMAIL_FROM", "Wishly <convites@example.com>")
    monkeypatch.setenv("PUBLIC_WEB_BASE", "https://wishly.example")
    ana, _ana_user = _auth(client, "ana@example.com")
    bia, bia_user = _auth(client, "bia@example.com")
    caio, _caio_user = _auth(client, "caio@example.com")
    list_id = client.get("/api/lists", headers=ana).json()["lists"][0]["id"]

    created = client.post(
        f"/api/lists/{list_id}/email-invites",
        json={"email": " dina@example.com ", "role": "editor"},
        headers=ana,
    )
    assert created.status_code == 200
    assert created.json()["kind"] == "invite"
    invite = created.json()["invite"]
    assert set(invite) == {"id", "email", "role", "expires_at", "status", "created_at"}
    assert invite["email"] == "dina@example.com"
    assert invite["role"] == "editor"
    assert invite["status"] == "pending"
    assert len(sent) == 1
    message = sent[0]["json"]
    assert message["to"] == ["dina@example.com"]
    assert "Natal" in message["text"] or "lista" in message["text"].lower()
    assert "sete dias" in message["text"]
    assert "editor" in message["text"]
    assert "https://wishly.example/c/" in message["text"]
    token = message["text"].split("https://wishly.example/c/", 1)[1].split()[0]
    digest = hashlib.sha256(token.encode()).hexdigest()
    with db.connect() as conn:
        stored = conn.execute("SELECT token_digest FROM email_invites WHERE id = ?", (invite["id"],)).fetchone()
    assert stored["token_digest"] == digest
    assert token not in str(invite)
    assert "token_digest" not in created.text

    preview = client.get(f"/api/invites/{token}/preview")
    assert preview.status_code == 200
    assert preview.json()["kind"] == "email"
    assert preview.json()["list_id"] == list_id
    assert preview.json()["role"] == "editor"
    assert "email" not in preview.json()
    assert "list_name" in preview.json()
    assert preview.json()["expires_at"] == invite["expires_at"]

    wrong_user = client.post(f"/api/invites/{token}/accept", headers=caio)
    assert wrong_user.status_code == 403
    assert _found(db.get_email_invite_by_digest(digest))["status"] == "pending"
    dina, dina_user = _auth(client, "dina@example.com")
    accepted = client.post(f"/api/invites/{token}/accept", headers=dina)
    assert accepted.status_code == 200
    assert accepted.json()["role"] == "editor"
    repeated = client.post(f"/api/invites/{token}/accept", headers=dina)
    assert repeated.status_code == 200
    assert _found(db.get_list_for_member(list_id, dina_user["id"]))["role"] == "editor"
    assert client.get(f"/api/invites/{token}/preview").status_code == 404

    generic = client.post(f"/api/lists/{list_id}/invites/viewer", headers=ana).json()
    generic_code = generic["invite_viewer_url"].rstrip("/").split("/")[-1]
    generic_preview = client.get(f"/api/invites/{generic_code}/preview")
    assert generic_preview.status_code == 200
    assert generic_preview.json()["kind"] == "link"
    assert generic_preview.json()["expires_at"] is None
    assert client.get(f"/api/invites/{generic_code}", headers=bia).status_code == 200

    cancelled = client.post(
        f"/api/lists/{list_id}/email-invites",
        json={"email": "cancel@example.com", "role": "viewer"},
        headers=ana,
    ).json()["invite"]
    cancelled_token = sent[-1]["json"]["text"].split("https://wishly.example/c/", 1)[1].split()[0]
    assert (
        client.delete(
            f"/api/lists/{list_id}/email-invites/{cancelled['id']}",
            headers=ana,
        ).status_code
        == 204
    )
    assert client.post(f"/api/invites/{cancelled_token}/accept", headers=caio).status_code == 404

    replaced = client.post(
        f"/api/lists/{list_id}/email-invites",
        json={"email": "replace@example.com", "role": "viewer"},
        headers=ana,
    ).json()["invite"]
    old_token = sent[-1]["json"]["text"].split("https://wishly.example/c/", 1)[1].split()[0]
    resent = client.post(
        f"/api/lists/{list_id}/email-invites/{replaced['id']}/resend",
        headers=ana,
    )
    assert resent.status_code == 200
    new_token = sent[-1]["json"]["text"].split("https://wishly.example/c/", 1)[1].split()[0]
    assert new_token != old_token
    assert client.post(f"/api/invites/{old_token}/accept", headers=caio).status_code == 404
    assert client.get(f"/api/invites/{new_token}/preview").status_code == 200

    expired_token = "expired-token"
    expired = db.upsert_email_invite(
        list_id,
        "expired@example.com",
        "viewer",
        hashlib.sha256(expired_token.encode()).hexdigest(),
        "2000-01-01T00:00:00+00:00",
    )
    assert client.get(f"/api/invites/{expired_token}/preview").status_code == 404
    assert client.post(f"/api/invites/{expired_token}/accept", headers=caio).status_code == 404
    assert db.get_email_invite_by_digest(hashlib.sha256(expired_token.encode()).hexdigest()) is None
    assert expired["status"] == "expired"

    listing = client.get(f"/api/lists/{list_id}/email-invites", headers=ana)
    assert listing.status_code == 200
    assert all(invite["status"] in {"pending", "failed"} for invite in listing.json()["invites"])
    assert all("token_digest" not in invite for invite in listing.json()["invites"])


def test_email_invite_delivery_failure_is_recoverable_and_rate_limited(client, monkeypatch, caplog):
    import httpx

    from app import db
    from app.limit import invite_limiter

    invite_limiter.limit = 5
    invite_limiter.reset()
    monkeypatch.setenv("RESEND_API_KEY", "test-resend-key")
    monkeypatch.setenv("WISHLY_EMAIL_FROM", "Wishly <convites@example.com>")
    monkeypatch.setenv("PUBLIC_WEB_BASE", "https://wishly.example")
    ana, _ana_user = _auth(client, "ana@example.com")
    list_id = client.get("/api/lists", headers=ana).json()["lists"][0]["id"]

    failed_messages = []

    def failing_post(url, *, headers, json, timeout):
        failed_messages.append(json)
        return httpx.Response(503, json={"message": "provider-secret-response"})

    monkeypatch.setattr(httpx, "post", failing_post)
    with caplog.at_level("INFO"):
        failed = client.post(
            f"/api/lists/{list_id}/email-invites",
            json={"email": "failure@example.com", "role": "viewer"},
            headers=ana,
        )
    assert failed.status_code == 502
    assert failed.json()["detail"] == "Não foi possível enviar o convite por e-mail. Tente novamente."
    failed_token = failed_messages[0]["text"].split("https://wishly.example/c/", 1)[1].split()[0]
    listed = client.get(f"/api/lists/{list_id}/email-invites", headers=ana).json()["invites"]
    invite = next(item for item in listed if item["email"] == "failure@example.com")
    assert invite["status"] == "failed"
    assert "token_digest" not in invite
    with db.connect() as conn:
        old_digest = conn.execute("SELECT token_digest FROM email_invites WHERE id = ?", (invite["id"],)).fetchone()[
            "token_digest"
        ]
    assert "invite email failed http=503 name=-" in caplog.text
    assert "failure@example.com" not in caplog.text
    assert "provider-secret-response" not in caplog.text
    assert old_digest not in caplog.text
    assert failed_token not in caplog.text
    assert f"https://wishly.example/c/{failed_token}" not in caplog.text

    sent = []

    def successful_post(url, *, headers, json, timeout):
        sent.append(json)
        return httpx.Response(200, json={"id": "resend-message-id"})

    monkeypatch.setattr(httpx, "post", successful_post)
    resent = client.post(f"/api/lists/{list_id}/email-invites/{invite['id']}/resend", headers=ana)
    assert resent.status_code == 200
    assert resent.json()["invite"]["status"] == "pending"
    assert sent
    with db.connect() as conn:
        new_digest = conn.execute("SELECT token_digest FROM email_invites WHERE id = ?", (invite["id"],)).fetchone()[
            "token_digest"
        ]
    assert new_digest != old_digest
    assert db.get_email_invite_by_digest(old_digest) is None
    assert client.delete(f"/api/lists/{list_id}/email-invites/{invite['id']}", headers=ana).status_code == 204
    assert next(item for item in db.list_email_invites(list_id) if item["id"] == invite["id"])["status"] == "cancelled"

    invite_limiter.limit = 1
    invite_limiter.reset()
    try:
        first = client.post(
            f"/api/lists/{list_id}/email-invites",
            json={"email": "first@example.com", "role": "viewer"},
            headers=ana,
        )
        blocked = client.post(
            f"/api/lists/{list_id}/email-invites",
            json={"email": "second@example.com", "role": "viewer"},
            headers=ana,
        )
        assert first.status_code == 200
        assert blocked.status_code == 429
    finally:
        invite_limiter.limit = 5
        invite_limiter.reset()


def test_changing_the_link_replaces_store_and_price(client, monkeypatch):
    def fake(url):
        if "amazon." in url:
            return Extracted(
                image_url="https://m.media-amazon.com/images/I/echo.jpg",
                price=199.0,
                currency="BRL",
                title="Echo Dot",
                status="ok",
                image_source="json-ld",
                price_source="json-ld",
                final_url=url,
            )
        return _ok(url)

    monkeypatch.setattr("app.main.extract_product", fake)
    headers, _user = _auth(client, "link@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110"},
        headers=headers,
    )
    assert created.status_code == 201
    item_id = created.json()["id"]
    original = _saved(client, headers, list_id, item_id)
    assert original["store"] == "KaBuM!"
    assert original["price"] == 6196.39
    edited = client.patch(
        f"/api/items/{item_id}",
        json={
            "name": "PS5",
            "url": "https://www.amazon.com.br/dp/B09B8XVSDP",
            "price": 6196.39,
            "image_url": original["image_url"],
            "currency": "BRL",
        },
        headers=headers,
    )
    assert edited.status_code == 200
    assert edited.json()["status"] == "pending"
    assert edited.json()["store"] == "Amazon"
    assert edited.json()["price"] is None
    settled = _saved(client, headers, list_id, item_id)
    assert settled["store"] == "Amazon"
    assert settled["price"] == 199.0
    assert settled["name"] == "Echo Dot"
    assert "amazon" in (settled["image_url"] or "")
    assert settled["status"] == "ok"


def test_blank_name_uses_the_page_title_and_a_typed_name_stays(client, monkeypatch):
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            title="Smart Tv 50u7066",
            price=1788.8,
            currency="BRL",
            image_url="https://images.kabum.com.br/tv.jpg",
            status="ok",
            price_source="kabum-api",
            scrape_error="ok kabum-api http=200",
            final_url=url,
        ),
    )
    headers, _user = _auth(client, "nome@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"url": "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g"},
        headers=headers,
    )
    assert created.status_code == 201
    assert created.json()["name"] == "Buscando nome…"
    saved = _saved(client, headers, list_id, created.json()["id"])
    assert saved["name"] == "Smart Tv 50u7066"
    assert saved["price"] == 1788.8
    assert "kabum-api" in (saved["scrape_error"] or "")
    typed = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Minha TV", "url": "https://www.kabum.com.br/produto/1/outra-tv"},
        headers=headers,
    )
    assert _saved(client, headers, list_id, typed.json()["id"])["name"] == "Minha TV"


def test_block_page_title_is_replaced_by_the_slug(client, monkeypatch):
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            title="Access Denied",
            status="failed",
            message="Essa loja bloqueia a busca automática; edite o preço manualmente",
            http_status=403,
            scrape_error="blocked reason=http-403 http=403 via=curl_cffi len=491",
            final_url=url,
        ),
    )
    headers, _user = _auth(client, "bloqueio@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"url": "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g-dled-50-4k-wi-fi-roku-tv-aoc"},
        headers=headers,
    )
    saved = _saved(client, headers, list_id, created.json()["id"])
    assert saved["name"] == "Smart Tv 50u7066 78g Dled 50 4k Wi Fi Roku Tv Aoc"
    assert saved["message"].startswith("Essa loja bloqueia")


def test_refresh_renames_an_access_denied_item(client, monkeypatch):
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            status="failed",
            message="Essa loja bloqueia a busca automática; edite o preço manualmente",
            http_status=403,
            scrape_error="blocked reason=http-403",
            final_url=url,
        ),
    )
    headers, _user = _auth(client, "renomear@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={
            "name": "Access Denied",
            "url": "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g-dled-50-4k-wi-fi-roku-tv-aoc",
        },
        headers=headers,
    )
    item_id = created.json()["id"]
    refreshed = client.post(f"/api/items/{item_id}/refresh", headers=headers)
    assert refreshed.status_code == 200
    assert _saved(client, headers, list_id, item_id)["name"] == "Smart Tv 50u7066 78g Dled 50 4k Wi Fi Roku Tv Aoc"


def test_failed_scrape_names_the_item_from_the_slug(client, monkeypatch):
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            status="failed",
            message="Não consegui ler o preço; edite manualmente",
            scrape_error="parse http=200",
            final_url=url,
        ),
    )
    headers, _user = _auth(client, "slug@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"url": "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g"},
        headers=headers,
    )
    saved = _saved(client, headers, list_id, created.json()["id"])
    assert saved["name"].startswith("Smart Tv 50u7066 78g")
    assert saved["message"] == "Não consegui ler o preço; edite manualmente"


def test_refresh_replaces_a_missing_price(client, monkeypatch):
    calls = {"n": 0}

    def fake(url):
        calls["n"] += 1
        if calls["n"] == 1:
            return Extracted(
                status="failed",
                message="Não consegui ler o preço; edite manualmente",
                scrape_error="parse",
                title="TV",
                final_url=url,
            )
        return Extracted(
            status="ok",
            title="TV",
            price=1788.8,
            currency="BRL",
            image_url="https://images.kabum.com.br/tv.jpg",
            price_source="kabum-api",
            scrape_error="ok kabum-api",
            final_url=url,
        )

    monkeypatch.setattr("app.main.extract_product", fake)
    headers, _user = _auth(client, "atualizar@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "TV da sala", "url": "https://www.kabum.com.br/produto/1071513/smart-tv"},
        headers=headers,
    )
    item_id = created.json()["id"]
    assert _saved(client, headers, list_id, item_id)["price"] is None
    refreshed = client.post(f"/api/items/{item_id}/refresh", headers=headers)
    assert refreshed.status_code == 200
    saved = _saved(client, headers, list_id, item_id)
    assert saved["name"] == "TV da sala"
    assert saved["price"] == 1788.8
    assert saved["image_url"].endswith("tv.jpg")


def test_price_drop_is_recorded_and_cron_stays_off(client, monkeypatch):
    prices = {"n": 0}

    def fake(url):
        prices["n"] += 1
        return Extracted(
            title="TV",
            price=100 if prices["n"] == 1 else 80,
            currency="BRL",
            status="ok",
            image_url="https://images.example.com/tv.jpg",
            final_url=url,
        )

    monkeypatch.setattr("app.main.extract_product", fake)
    headers, _user = _auth(client, "preco@example.com")
    assert client.post("/api/cron/check-prices").status_code == 404
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "TV", "url": "https://www.kabum.com.br/produto/1/tv"},
        headers=headers,
    )
    item_id = created.json()["id"]
    client.post(f"/api/items/{item_id}/refresh", headers=headers)
    listed = client.get(f"/api/lists/{list_id}/items", headers=headers).json()
    item = next(entry for entry in listed["items"] if entry["id"] == item_id)
    assert item["price"] == 80
    assert item["price_drop"] == 20
    history = client.get(f"/api/items/{item_id}/prices", headers=headers).json()
    assert history["lowest"] == 80
    assert history["highest"] == 100
    notes = client.get("/api/notifications", headers=headers).json()
    assert notes["unread"] >= 1


def test_notes_details_and_manual_order(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: Extracted(status="failed", final_url=url))
    headers, _user = _auth(client, "ordem@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]

    def add(name):
        response = client.post(
            f"/api/lists/{list_id}/items",
            json={
                "name": name,
                "url": f"https://www.kabum.com.br/produto/{name}",
                "priority": "talvez",
                "note": "rascunho",
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    first = add("alfa")
    second = add("beta")
    patched = client.patch(
        f"/api/items/{first}",
        json={
            "priority": "muito",
            "note": "Presente da sala",
            "color": "azul",
            "size_label": "M",
            "voltage": "110V",
            "quantity": 2,
        },
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["priority"] == "muito"
    assert body["note"] == "Presente da sala"
    assert body["color"] == "azul"
    assert body["size_label"] == "M"
    assert body["voltage"] == "110V"
    assert body["quantity"] == 2
    cleared = client.patch(f"/api/items/{first}", json={"color": "", "quantity": None}, headers=headers)
    assert cleared.json()["color"] is None
    assert cleared.json()["quantity"] is None
    rejected = client.post(f"/api/lists/{list_id}/items/reorder", json={"ids": [second]}, headers=headers)
    assert rejected.status_code == 400
    ordered = client.post(f"/api/lists/{list_id}/items/reorder", json={"ids": [second, first]}, headers=headers)
    assert ordered.status_code == 200
    listed = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"]
    by_id = {item["id"]: item for item in listed}
    assert by_id[second]["position"] < by_id[first]["position"]
    assert by_id[second]["note"] == "rascunho"
    assert by_id[second]["priority"] == "talvez"
    again = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"]
    again_by_id = {item["id"]: item for item in again}
    assert again_by_id[second]["position"] < again_by_id[first]["position"]
    kitchen = client.post(f"/api/lists/{list_id}/categories", json={"name": "Cozinha"}, headers=headers)
    assert kitchen.status_code == 201
    kitchen_id = kitchen.json()["id"]
    placed = []
    for name in ("panela", "copo", "prato"):
        created = client.post(
            f"/api/lists/{list_id}/items",
            json={"name": name, "url": f"https://www.kabum.com.br/produto/{name}", "category_id": kitchen_id},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        placed.append(created.json()["id"])
    everyone = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"]
    ids = [item["id"] for item in sorted(everyone, key=lambda item: item["position"])]
    moved = [placed[2], placed[0], placed[1]] + [item_id for item_id in ids if item_id not in placed]
    saved = client.post(f"/api/lists/{list_id}/items/reorder", json={"ids": moved}, headers=headers)
    assert saved.status_code == 200, saved.text
    persisted = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"]
    order = [item["id"] for item in sorted(persisted, key=lambda item: (item["position"], item["created_at"]))]
    assert order == moved
    kitchen_items = [item for item in persisted if item["category_id"] == kitchen_id]
    kitchen_items.sort(key=lambda item: item["position"])
    assert [item["id"] for item in kitchen_items] == [placed[2], placed[0], placed[1]]


def test_create_keeps_typed_price_and_details(client, monkeypatch):
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            title="Da loja",
            price=50,
            currency="USD",
            status="ok",
            image_url="https://images.example.com/loja.jpg",
            final_url=url,
        ),
    )
    headers, _user = _auth(client, "detalhe@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={
            "url": "https://www.kabum.com.br/produto/9/caixa",
            "priority": "muito",
            "note": "azul marinho",
            "color": "azul",
            "size_label": "M",
            "voltage": "220V",
            "quantity": 2,
            "price": 12.5,
            "currency": "BRL",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = _saved(client, headers, list_id, created.json()["id"])
    assert body["name"] == "Da loja"
    assert body["priority"] == "muito"
    assert body["note"] == "azul marinho"
    assert body["color"] == "azul"
    assert body["size_label"] == "M"
    assert body["voltage"] == "220V"
    assert body["quantity"] == 2
    assert body["price"] == 12.5
    assert body["currency"] == "BRL"


def test_extension_origin_is_allowed(client):
    response = client.get("/api/health", headers={"Origin": "chrome-extension://abcdefghijklmnop"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "chrome-extension://abcdefghijklmnop"


def test_debug_fetch_stays_off_unless_enabled(client, monkeypatch):
    assert client.get("/api/debug/fetch", params={"url": "https://example.com/produto"}).status_code == 404
    monkeypatch.setenv("WISHLY_DEBUG_FETCH", "1")
    monkeypatch.setattr(
        "app.main.extract_product",
        lambda url: Extracted(
            status="ok",
            price=10,
            currency="BRL",
            title="Copo",
            scrape_error="ok parse",
            http_status=200,
            via="test",
            final_url=url,
        ),
    )
    opened = client.get("/api/debug/fetch", params={"url": "https://example.com/produto"})
    assert opened.status_code == 200
    assert opened.json()["scrape_error"] == "ok parse"
    assert opened.json()["price"] == 10


def test_health_can_time_the_database(client):
    response = client.get("/api/health?db=1")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["database"] == "sqlite"
    assert body["db_ms"] >= 0


def test_list_reads_use_one_connection(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client, "pool@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110"},
        headers=headers,
    )
    from app import db

    db.checkouts = 0
    items = client.get(f"/api/lists/{list_id}/items", headers=headers)
    assert items.status_code == 200
    assert items.json()["totals"] == [{"currency": "BRL", "amount": 6196.39}]
    assert db.checkouts == 1
    db.checkouts = 0
    listed = client.get("/api/lists", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["lists"][0]["item_count"] == 1
    assert db.checkouts == 1


def _track_open_connections(monkeypatch):
    from app import db

    real_checkout = db.checkout
    state = {"open": 0}

    def tracked():
        conn = real_checkout()
        state["open"] += 1
        release = conn._release
        assert release is not None

        def counted_release():
            state["open"] -= 1
            release()

        conn._release = counted_release
        return conn

    monkeypatch.setattr(db, "checkout", tracked)
    return state


def test_store_image_download_holds_no_database_connection(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    headers, _user = _auth(client, "image-pool@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    item = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110"},
        headers=headers,
    ).json()
    share = client.post(f"/api/lists/{list_id}/share", headers=headers).json()
    open_connections = _track_open_connections(monkeypatch)
    seen = []

    def fake_fetch_image(url, referer=None, timeout=15.0):
        seen.append(open_connections["open"])
        return b"\xff\xd8\xff\xe0jpeg", "image/jpeg"

    monkeypatch.setattr("app.main.fetch_image", fake_fetch_image)
    monkeypatch.setattr("app.main._image_cache", __import__("collections").OrderedDict())
    owned = client.get(f"/api/items/{item['id']}/image", headers=headers)
    assert owned.status_code == 200
    monkeypatch.setattr("app.main._image_cache", __import__("collections").OrderedDict())
    shared = client.get(f"/api/share/{share['short_code']}/items/{item['id']}/image")
    assert shared.status_code == 200
    assert shared.content == b"\xff\xd8\xff\xe0jpeg"
    assert seen == [0, 0]
    assert open_connections["open"] == 0
    stranger, _ = _auth(client, "image-stranger@example.com")
    assert client.get(f"/api/items/{item['id']}/image", headers=stranger).status_code == 404


def test_login_rehashes_an_old_password(client):
    from argon2 import PasswordHasher

    headers, user = _auth(client, "rehash@example.com")
    old = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)
    from app import db

    db.set_password_hash(user["id"], old.hash("senha-forte"))
    logged = client.post("/api/auth/login", json={"email": "rehash@example.com", "password": "senha-forte"})
    assert logged.status_code == 200
    stored = db.get_user_by_email("rehash@example.com")
    assert stored is not None
    from app.auth import password_needs_rehash

    assert password_needs_rehash(stored["password_hash"]) is False
    assert client.get("/api/auth/me", headers=headers).status_code == 200


def test_profile_name_email_password_and_avatar(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: Extracted(status="failed", final_url=url))
    headers, user = _auth(client, "perfil@example.com")
    renamed = client.patch("/api/me", json={"display_name": "Ana Souza"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["display_name"] == "Ana Souza"
    assert "token_version" not in renamed.json()
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    members = client.get(f"/api/lists/{list_id}/members", headers=headers).json()["members"]
    assert members[0]["label"] == "Ana Souza"
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Copo", "url": "https://www.kabum.com.br/produto/1/copo"},
        headers=headers,
    )
    assert created.json()["added_by_label"] == "Ana Souza"
    reserved = client.post(f"/api/items/{created.json()['id']}/reservation", json={}, headers=headers)
    assert reserved.status_code == 200
    assert reserved.json()["reserved_label"] == "Ana Souza"

    _auth(client, "outra@example.com")
    taken = client.post("/api/me/email", json={"email": "outra@example.com", "password": "errada"}, headers=headers)
    assert taken.status_code == 401
    taken = client.post(
        "/api/me/email", json={"email": "outra@example.com", "password": "senha-forte"}, headers=headers
    )
    assert taken.status_code == 409
    started = client.post(
        "/api/me/email", json={"email": "ana.nova@example.com", "password": "senha-forte"}, headers=headers
    )
    assert started.status_code == 202, started.text
    from outbox import last_code

    moved = client.post(
        "/api/me/email/confirm", json={"code": last_code("ana.nova@example.com", "email_change-code")}, headers=headers
    )
    assert moved.status_code == 200, moved.text
    headers = {"Authorization": f"Bearer {moved.json()['token']}"}
    assert moved.json()["user"]["email"] == "ana.nova@example.com"

    same = client.post(
        "/api/me/password",
        json={"current_password": "senha-forte", "new_password": "curta"},
        headers=headers,
    )
    assert same.status_code == 400
    changed = client.post(
        "/api/me/password",
        json={"current_password": "senha-forte", "new_password": "senha-nova-1"},
        headers=headers,
    )
    assert changed.status_code == 200, changed.text
    assert client.get("/api/me", headers=headers).status_code == 401
    headers = {"Authorization": f"Bearer {changed.json()['token']}"}
    assert client.get("/api/me", headers=headers).status_code == 200

    junk = client.put("/api/me/avatar", content=b"not-an-image", headers={**headers, "content-type": "image/jpeg"})
    assert junk.status_code == 400
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    saved = client.put("/api/me/avatar", content=jpeg, headers={**headers, "content-type": "image/jpeg"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_avatar"] is True
    photo = client.get(f"/api/users/{user['id']}/avatar")
    assert photo.status_code == 200
    assert photo.content == jpeg
    assert photo.headers["etag"]
    cached = client.get(f"/api/users/{user['id']}/avatar", headers={"If-None-Match": photo.headers["etag"]})
    assert cached.status_code == 304
    removed = client.delete("/api/me/avatar", headers=headers)
    assert removed.status_code == 200
    assert removed.json()["has_avatar"] is False
    assert client.get(f"/api/users/{user['id']}/avatar").status_code == 404


def test_display_name_is_current_on_members_and_items(client, monkeypatch):
    monkeypatch.setattr("app.main.extract_product", lambda url: Extracted(status="failed", final_url=url))
    headers, _user = _auth(client, "cesaraugustow17@example.com")
    listed = client.get("/api/lists", headers=headers).json()["lists"][0]
    list_id = listed["id"]
    owner = listed["members"][0]
    assert owner["role"] == "owner"
    assert owner["label"] == "Cesaraugustow17"
    assert owner["initials"] == "CE"

    renamed = client.patch("/api/me", json={"display_name": "César Willemberg"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["display_name"] == "César Willemberg"

    listed = client.get("/api/lists", headers=headers).json()["lists"][0]
    assert listed["members"][0]["label"] == "César Willemberg"
    assert listed["members"][0]["initials"] == "CW"
    members = client.get(f"/api/lists/{list_id}/members", headers=headers).json()["members"]
    assert members[0]["label"] == "César Willemberg"
    assert members[0]["initials"] == "CW"
    assert members[0]["role"] == "owner"

    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Copo", "url": "https://www.kabum.com.br/produto/1/copo"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]
    assert created.json()["added_by_label"] == "César Willemberg"

    again = client.patch("/api/me", json={"display_name": "César W"}, headers=headers)
    assert again.status_code == 200
    reserved = client.post(f"/api/items/{item_id}/reservation", json={}, headers=headers)
    assert reserved.status_code == 200, reserved.text
    assert reserved.json()["added_by_label"] == "César W"
    assert reserved.json()["reserved_label"] == "César W"

    client.patch("/api/me", json={"display_name": "César Willemberg"}, headers=headers)
    shown = client.patch(f"/api/lists/{list_id}/settings", json={"show_reservations": True}, headers=headers)
    assert shown.status_code == 200, shown.text
    loaded = client.get(f"/api/lists/{list_id}/items", headers=headers).json()
    assert loaded["list"]["members"][0]["label"] == "César Willemberg"
    item = next(entry for entry in loaded["items"] if entry["id"] == item_id)
    assert item["added_by_label"] == "César Willemberg"
    assert item["reserved_label"] == "César Willemberg"


def test_editing_an_item_does_not_look_up_an_unchanged_link(client, monkeypatch):
    """A store that is down (or a host that no longer resolves) must not block editing a name or note."""
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    headers, _user = _auth(client, "editar@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Cafeteira", "url": "https://loja.example/cafeteira"},
        headers=headers,
    )
    item_id = created.json()["id"]

    def unreachable(url):
        raise ValueError("Não encontramos esse endereço. Confira o link.")

    monkeypatch.setattr("app.main.ensure_public_url", unreachable)

    same_link = client.patch(
        f"/api/items/{item_id}",
        json={"url": "https://loja.example/cafeteira", "name": "Cafeteira nova", "note": "Cor preta"},
        headers=headers,
    )
    assert same_link.status_code == 200
    assert same_link.json()["name"] == "Cafeteira nova"
    assert same_link.json()["note"] == "Cor preta"

    other_link = client.patch(
        f"/api/items/{item_id}",
        json={"url": "https://outra-loja.example/cafeteira"},
        headers=headers,
    )
    assert other_link.status_code == 400
    assert other_link.json()["detail"] == "Não encontramos esse endereço. Confira o link."


# --- Scrape attempts and the per-store report ---


def _attempts():
    from app import db

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT item_id, domain, trigger, status, kind, via, proxy_used, price_found, image_found, duration_ms "
            "FROM scrape_attempts ORDER BY created_at ASC"
        ).fetchall()
    return [dict(row) for row in rows]


def test_scrape_attempts_are_recorded_for_create_refresh_cache_and_cron(client, monkeypatch):
    calls = []

    def fake(url, **kwargs):
        calls.append(kwargs)
        return replace(_ok(url), kind="ok", reason="json-ld", via="curl_cffi")

    monkeypatch.setattr("app.main.extract_product", fake)
    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    headers, _user = _auth(client, "tentativas@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    url = "https://www.kabum.com.br/produto/953110/ps5"
    first = client.post(f"/api/lists/{list_id}/items", json={"name": "PS5", "url": url}, headers=headers).json()
    client.post(f"/api/lists/{list_id}/items", json={"name": "PS5 de novo", "url": url}, headers=headers)
    assert client.post(f"/api/items/{first['id']}/refresh", headers=headers).status_code == 200

    monkeypatch.setenv("WISHLY_CRON_SECRET", "cron-secret-for-tests")
    monkeypatch.delenv("WISHLY_PROXY_ON_CRON", raising=False)
    assert client.post("/api/cron/check-prices", headers={"x-cron-secret": "cron-secret-for-tests"}).status_code == 200
    assert all(call == {"allow_proxy": False} for call in calls[-2:])
    monkeypatch.setenv("WISHLY_PROXY_ON_CRON", "1")
    assert client.post("/api/cron/check-prices", headers={"x-cron-secret": "cron-secret-for-tests"}).status_code == 200
    assert calls[-1] == {"allow_proxy": True}

    rows = _attempts()
    assert [row["trigger"] for row in rows[:3]] == ["create", "create", "refresh"]
    assert {row["trigger"] for row in rows[3:]} == {"cron"}
    assert len(rows) == 7
    assert rows[0]["via"] == "curl_cffi"
    assert rows[1]["via"] == "cache"
    assert rows[0]["item_id"] == first["id"]
    assert {row["domain"] for row in rows} == {"kabum.com.br"}
    assert all(row["status"] == "ok" and row["kind"] == "ok" and row["price_found"] == 1 for row in rows)
    assert all(row["duration_ms"] is not None and row["duration_ms"] >= 0 for row in rows)


def test_a_broken_attempt_log_never_stops_the_item_from_saving(client, monkeypatch):
    from app import db

    def broken(**kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    monkeypatch.setattr(db, "record_scrape_attempt", broken)
    headers, _user = _auth(client, "log-quebrado@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "PS5", "url": "https://www.kabum.com.br/produto/953110/ps5"},
        headers=headers,
    )
    assert created.status_code == 201
    saved = _saved(client, headers, list_id, created.json()["id"])
    assert saved["status"] == "ok"
    assert saved["price"] == 6196.39


def test_a_crashing_scrape_is_recorded_as_an_exception(client, monkeypatch):
    def crash(url):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr("app.main.extract_product", crash)
    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    headers, _user = _auth(client, "quebrou@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    created = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Copo", "url": "https://loja.example.com/p/copo"},
        headers=headers,
    )
    assert created.status_code == 201
    rows = _attempts()
    assert len(rows) == 1
    assert rows[0]["domain"] == "loja.example.com"
    assert rows[0]["status"] == "failed"
    assert rows[0]["kind"] == "exception"


def test_item_link_with_an_odd_port_is_refused(client):
    headers, _user = _auth(client, "porta@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    refused = client.post(
        f"/api/lists/{list_id}/items",
        json={"name": "Painel", "url": "http://loja.example.com:8080/painel"},
        headers=headers,
    )
    assert refused.status_code == 400
    assert "porta" in refused.json()["detail"]


def test_scrape_report_needs_the_debug_token_and_groups_by_store(client, monkeypatch):
    from datetime import timedelta

    from app import db

    monkeypatch.delenv("WISHLY_DEBUG_FETCH", raising=False)
    monkeypatch.delenv("WISHLY_DEBUG_TOKEN", raising=False)
    assert client.get("/api/debug/scrape-report").status_code == 404
    monkeypatch.setenv("WISHLY_DEBUG_TOKEN", "token-de-debug-longo")
    assert client.get("/api/debug/scrape-report").status_code == 404
    assert client.get("/api/debug/scrape-report", headers={"x-wishly-debug": "errado"}).status_code == 404

    now = datetime.now(timezone.utc)
    db.record_scrape_attempt(
        domain="kabum.com.br",
        trigger="create",
        status="ok",
        kind="ok",
        via="kabum-api",
        price_found=True,
        image_found=True,
        duration_ms=100,
        now=now - timedelta(days=120),
    )
    db.record_scrape_attempt(
        domain="kabum.com.br",
        trigger="create",
        status="ok",
        kind="ok",
        via="kabum-api",
        price_found=True,
        image_found=True,
        duration_ms=200,
    )
    db.record_scrape_attempt(
        domain="kabum.com.br",
        trigger="refresh",
        status="failed",
        kind="blocked",
        via="curl_cffi",
        proxy_used=True,
        duration_ms=400,
    )
    db.record_scrape_attempt(
        domain="magazineluiza.com.br",
        trigger="create",
        status="ok",
        kind="ok",
        via="scraperapi",
        proxy_used=True,
        price_found=True,
        duration_ms=9000,
    )
    db.record_scrape_attempt(
        domain="magazineluiza.com.br", trigger="cron", status="failed", kind="blocked", via="httpx", duration_ms=1000
    )
    db.record_scrape_attempt(
        domain="magazineluiza.com.br",
        trigger="create",
        status="partial",
        kind="parse",
        via="httpx",
        image_found=True,
        duration_ms=2000,
    )
    db.record_scrape_attempt(
        domain="pichau.com.br",
        trigger="create",
        status="failed",
        kind="not_found",
        via="curl_cffi",
        duration_ms=50,
        now=now - timedelta(days=40),
    )

    good = {"x-wishly-debug": "token-de-debug-longo"}
    assert client.get("/api/debug/scrape-report", params={"days": 0}, headers=good).status_code == 400
    assert client.get("/api/debug/scrape-report", params={"days": "abc"}, headers=good).status_code == 400
    report = client.get("/api/debug/scrape-report", headers=good)
    assert report.status_code == 200
    body = report.json()
    assert body["days"] == 30
    # The 120-day-old row was pruned when the next one was stored; the 40-day-old one is outside the window.
    assert body["total"] == 5
    stores = {entry["domain"]: entry for entry in body["domains"]}
    assert [entry["domain"] for entry in body["domains"]] == ["magazineluiza.com.br", "kabum.com.br"]
    assert stores["kabum.com.br"] == {
        "domain": "kabum.com.br",
        "total": 2,
        "ok": 1,
        "partial": 0,
        "failed": 1,
        "kinds": {"ok": 1, "blocked": 1},
        "price_found": 1,
        "image_found": 1,
        "proxy_used": 1,
        "proxy_success": 0,
        "avg_duration_ms": 300,
    }
    assert stores["magazineluiza.com.br"]["proxy_used"] == 1
    assert stores["magazineluiza.com.br"]["proxy_success"] == 1
    assert stores["magazineluiza.com.br"]["kinds"] == {"ok": 1, "blocked": 1, "parse": 1}
    wide = client.get("/api/debug/scrape-report", params={"days": 60}, headers=good).json()
    assert wide["total"] == 6
    with db.connect() as conn:
        assert db._count(conn.execute("SELECT COUNT(*) AS n FROM scrape_attempts").fetchone()) == 6


def test_debug_fetch_accepts_the_token_and_records_the_attempt(client, monkeypatch):
    monkeypatch.delenv("WISHLY_DEBUG_FETCH", raising=False)
    monkeypatch.setenv("WISHLY_DEBUG_TOKEN", "token-de-debug-longo")
    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    monkeypatch.setattr("app.main.extract_product", lambda url: _ok(url))
    url = "https://www.kabum.com.br/produto/953110/ps5"
    assert (
        client.get("/api/debug/fetch", params={"url": url}, headers={"x-wishly-debug": "token-errado"}).status_code
        == 404
    )
    opened = client.get("/api/debug/fetch", params={"url": url}, headers={"x-wishly-debug": "token-de-debug-longo"})
    assert opened.status_code == 200
    assert opened.json()["price"] == 6196.39
    rows = _attempts()
    assert [(row["trigger"], row["domain"], row["item_id"]) for row in rows] == [("debug", "kabum.com.br", None)]


def test_scrape_report_route_is_not_in_openapi():
    from app.main import app

    assert "/api/debug/scrape-report" not in app.openapi()["paths"]


def test_scrape_attempts_migration_upgrades_and_downgrades(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("WISHLY_DB", raising=False)
    path = tmp_path / "migrations.db"
    monkeypatch.setenv("QUERO_DB", str(path))
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    command.upgrade(cfg, "head")

    def state():
        conn = sqlite3.connect(path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            columns = [row[1] for row in conn.execute("PRAGMA table_info(scrape_attempts)")]
        finally:
            conn.close()
        return tables, indexes, version, columns

    tables, indexes, version, columns = state()
    assert "scrape_attempts" in tables
    assert {"ix_scrape_attempts_domain", "ix_scrape_attempts_created"} <= indexes
    assert version == "017_santa_participant_user"
    assert "url" not in columns
    assert {"domain", "trigger", "status", "kind", "proxy_used", "duration_ms", "created_at"} <= set(columns)
    command.downgrade(cfg, "011_subcategories")
    tables, indexes, version, _ = state()
    assert "scrape_attempts" not in tables
    assert version == "011_subcategories"
    command.upgrade(cfg, "head")
    assert state()[2] == "017_santa_participant_user"


# --- Role values and best-effort e-mail logs ---


def test_invite_role_is_normalized_and_bad_values_answer_400_in_portuguese():
    from fastapi import HTTPException

    from app.main import _clean_invite_role

    assert _clean_invite_role(" Editor ") == "editor"
    assert _clean_invite_role("VIEWER") == "viewer"
    for value in ("owner", "", "admin"):
        with pytest.raises(HTTPException) as raised:
            _clean_invite_role(value)
        assert raised.value.status_code == 400
        assert raised.value.detail == "Escolha Pode editar ou Só pode ver."


def test_price_email_failure_logs_the_account_not_the_address(monkeypatch, caplog):
    import httpx

    from app.mail import RenderedEmail
    from app.main import _send_price_email

    monkeypatch.setenv("RESEND_API_KEY", "test-resend-key")
    monkeypatch.setenv("WISHLY_EMAIL_FROM", "Wishly <alertas@example.com>")
    rendered = RenderedEmail(subject="O preço caiu", preheader="", html="<p>TV</p>", text="TV", shown=())

    def broken(*args, **kwargs):
        raise httpx.ConnectError("resend is down")

    monkeypatch.setattr(httpx, "post", broken)
    with caplog.at_level(logging.INFO, logger="wishly.api"):
        assert _send_price_email("pessoa@example.com", rendered, user_id="user-123") is False
    assert "user=user-123" in caplog.text
    assert "ConnectError" in caplog.text
    assert "pessoa@example.com" not in caplog.text

    caplog.clear()
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(422, json={"message": "invalid"}))
    with caplog.at_level(logging.INFO, logger="wishly.api"):
        assert _send_price_email("pessoa@example.com", rendered, user_id="user-123") is False
    assert "http=422" in caplog.text
    assert "pessoa@example.com" not in caplog.text


def test_price_email_sends_html_text_and_the_unsubscribe_header(monkeypatch):
    import httpx

    from app.mail import RenderedEmail
    from app.main import _send_price_email

    monkeypatch.setenv("RESEND_API_KEY", "test-resend-key")
    monkeypatch.setenv("WISHLY_EMAIL_FROM", "Wishly <alertas@example.com>")
    monkeypatch.setenv("PUBLIC_WEB_BASE", "https://wishly.example")
    calls = []

    def accepted(*args, **kwargs):
        calls.append(kwargs["json"])
        return httpx.Response(200, json={"id": "email-1"})

    monkeypatch.setattr(httpx, "post", accepted)
    rendered = RenderedEmail(subject="Assunto", preheader="", html="<p>HTML</p>", text="Texto", shown=())
    assert _send_price_email("pessoa@example.com", rendered, user_id="user-123") is True
    assert calls == [
        {
            "from": "Wishly <alertas@example.com>",
            "to": ["pessoa@example.com"],
            "subject": "Assunto",
            "html": "<p>HTML</p>",
            "text": "Texto",
            "headers": {"List-Unsubscribe": "<https://wishly.example/configuracoes>"},
        }
    ]


def test_password_change_refuses_the_current_password_and_reads_the_account_once(client, monkeypatch):
    from app import db

    headers, _user = _auth(client, "senha-igual@example.com")
    lookups = []
    real_lookup = db.get_user_by_email

    def counted(email):
        lookups.append(email)
        return real_lookup(email)

    monkeypatch.setattr(db, "get_user_by_email", counted)
    wrong = client.post(
        "/api/me/password",
        json={"current_password": "errada-demais", "new_password": "senha-nova-1"},
        headers=headers,
    )
    assert wrong.status_code == 401
    lookups.clear()
    same = client.post(
        "/api/me/password",
        json={"current_password": "senha-forte", "new_password": "senha-forte"},
        headers=headers,
    )
    assert same.status_code == 400
    assert same.json()["detail"] == "Escolha uma senha diferente da atual."
    assert lookups == ["senha-igual@example.com"]
    assert client.get("/api/me", headers=headers).status_code == 200


def test_return_annotations_do_not_become_response_models():
    from fastapi import FastAPI

    from app.main import _JsonRoute, app

    probe = FastAPI()
    probe.router.route_class = _JsonRoute

    @probe.get("/typed")
    def typed() -> dict[str, int]:
        return {"n": 1}

    @probe.get("/explicit", response_model=dict[str, str])
    def explicit() -> dict[str, int]:
        return {"n": 1}

    paths = probe.openapi()["paths"]
    assert paths["/typed"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {}
    assert paths["/explicit"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["type"] == "object"
    # An annotated handler is not validated against its annotation either.
    assert TestClient(probe).get("/typed").json() == {"n": 1}
    # The real routes keep the empty response schema the web and Flutter clients were generated from.
    lists = app.openapi()["paths"]["/api/lists"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert lists == {}


# --- Notification trash ---
def _notify(user_id, title):
    from app import db

    db.add_notification(user_id, "price_drop", title, "corpo", item_id=None, list_id=None)


def test_notifications_read_trash_restore_and_purge(client):
    ana, ana_user = _auth(client, "avisos@example.com")
    bia, bia_user = _auth(client, "avisos-bia@example.com")
    for title in ("Um", "Dois", "Tres"):
        _notify(ana_user["id"], title)
    _notify(bia_user["id"], "Da Bia")

    listed = client.get("/api/notifications", headers=ana).json()
    assert listed["unread"] == 3
    assert listed["trash_count"] == 0
    first, second, third = (row["id"] for row in listed["notifications"])
    assert all(row["deleted_at"] is None for row in listed["notifications"])

    # One notification read: only that one, and only for its owner.
    assert client.post(f"/api/notifications/{first}/read", headers=bia).status_code == 404
    assert client.post(f"/api/notifications/{first}/read", headers=ana).status_code == 204
    assert client.post(f"/api/notifications/{first}/read", headers=ana).status_code == 204
    after = client.get("/api/notifications", headers=ana).json()
    assert after["unread"] == 2
    assert [row["read"] for row in after["notifications"]].count(True) == 1

    # Deleting moves to the trash, leaves the unread count, and is private.
    assert client.delete(f"/api/notifications/{second}", headers=bia).status_code == 404
    assert client.delete(f"/api/notifications/{second}", headers=ana).status_code == 204
    assert client.delete(f"/api/notifications/{second}", headers=ana).status_code == 404
    shown = client.get("/api/notifications", headers=ana).json()
    assert second not in [row["id"] for row in shown["notifications"]]
    assert shown["unread"] == 1
    assert shown["trash_count"] == 1
    trash = client.get("/api/notifications", params={"scope": "trash"}, headers=ana).json()
    assert [row["id"] for row in trash["notifications"]] == [second]
    assert trash["notifications"][0]["deleted_at"]
    assert client.get("/api/notifications", params={"scope": "trash"}, headers=bia).json()["notifications"] == []
    assert client.get("/api/notifications", params={"scope": "nope"}, headers=ana).status_code == 422

    # A trashed notification cannot be marked read and "read all" ignores it.
    assert client.post(f"/api/notifications/{second}/read", headers=ana).status_code == 404
    assert client.post("/api/notifications/read", headers=ana).status_code == 204
    assert client.get("/api/notifications", headers=ana).json()["unread"] == 0

    # Only the trash can be purged; restoring brings it back as it was.
    assert client.delete(f"/api/notifications/{third}/permanent", headers=ana).status_code == 404
    assert client.post(f"/api/notifications/{third}/restore", headers=ana).status_code == 404
    assert client.post(f"/api/notifications/{second}/restore", headers=bia).status_code == 404
    assert client.post(f"/api/notifications/{second}/restore", headers=ana).status_code == 204
    restored = client.get("/api/notifications", headers=ana).json()
    assert second in [row["id"] for row in restored["notifications"]]
    assert restored["trash_count"] == 0

    client.delete(f"/api/notifications/{second}", headers=ana)
    assert client.delete(f"/api/notifications/{second}/permanent", headers=bia).status_code == 404
    assert client.delete(f"/api/notifications/{second}/permanent", headers=ana).status_code == 204
    assert client.delete(f"/api/notifications/{second}/permanent", headers=ana).status_code == 404
    gone = client.get("/api/notifications", params={"scope": "trash"}, headers=ana).json()
    assert gone["notifications"] == []
    assert gone["trash_count"] == 0
    assert client.get("/api/notifications", headers=bia).json()["unread"] == 1


def test_unread_count_covers_more_than_the_listed_page(client):
    headers, user = _auth(client, "muitos@example.com")
    for number in range(5):
        _notify(user["id"], f"Aviso {number}")
    page = client.get("/api/notifications", params={"limit": 2}, headers=headers).json()
    assert len(page["notifications"]) == 2
    assert page["unread"] == 5
