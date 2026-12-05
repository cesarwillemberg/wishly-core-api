import sqlite3
from datetime import datetime, timedelta, timezone

from app.santa_rules import delete_after

SECRET_KEYS = {"token", "token_hash", "email", "receiver", "receiver_id_drawn", "pairs", "assignments"}
NAMES = ["Ana", "Bia", "Caio", "Duda", "Edu", "Fabi", "Gabi", "Hugo", "Iara", "João"]


def _auth(client, email="ana@example.com", password="senha-forte"):
    from app import db
    from app.auth import hash_password

    db.register_user(email.strip().lower(), hash_password(password))
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


def _create(client, headers, **overrides):
    body = {"name": "Família", "participants": NAMES[:5], "exclusions": []}
    body.update(overrides)
    response = client.post("/api/secret-santa/groups", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _keys(value, found=None):
    """Every dictionary key anywhere in a JSON value."""
    found = set() if found is None else found
    if isinstance(value, dict):
        for key, inner in value.items():
            found.add(key)
            _keys(inner, found)
    elif isinstance(value, list):
        for inner in value:
            _keys(inner, found)
    return found


def _db_execute(sql, params=()):
    from app import db

    with db.connect() as conn:
        conn.execute(sql, params)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


# --- Creating and reading groups ---


def test_create_group_with_ten_people_and_a_couple(client):
    headers, _ = _auth(client)
    event = _iso(datetime.now(timezone.utc) + timedelta(days=20))
    group = _create(
        client,
        headers,
        participants=NAMES,
        exclusions=[[0, 1], [1, 0]],
        event_at=event,
        budget_min_cents=5000,
        budget_max_cents=10000,
    )
    assert group["status"] == "draft"
    assert group["draw_version"] == 0
    assert len(group["slug"]) == 12
    assert [p["name"] for p in group["participants"]] == sorted(NAMES, key=str.casefold)
    assert all(not p["claimed"] and not p["viewed"] and not p["has_wishlist"] for p in group["participants"])
    ids = {p["name"]: p["id"] for p in group["participants"]}
    assert {(e["giver_id"], e["receiver_id"]) for e in group["exclusions"]} == {
        (ids["Ana"], ids["Bia"]),
        (ids["Bia"], ids["Ana"]),
    }
    assert group["avoid_reciprocal"] is True
    assert group["budget_min_cents"] == 5000 and group["budget_max_cents"] == 10000
    assert group["event_at"] == event
    assert group["delete_after"] == delete_after(event, group["created_at"])
    assert not _keys(group) & SECRET_KEYS

    fetched = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json() == group

    listed = client.get("/api/secret-santa/groups", headers=headers).json()["groups"]
    assert [(g["id"], g["joined"], g["total"]) for g in listed] == [(group["id"], 0, 10)]


def test_delete_after_without_event_is_120_days_after_creation(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=["Ana", "Bia", "Caio"])
    created = datetime.fromisoformat(group["created_at"])
    expected = created + timedelta(days=120)
    assert abs(datetime.fromisoformat(group["delete_after"]) - expected) < timedelta(seconds=1)
    assert group["avoid_reciprocal"] is False


def test_create_group_validation(client):
    headers, _ = _auth(client)
    soon = datetime.now(timezone.utc)
    cases = [
        ({"name": ""}, "Dê um nome"),
        ({"name": "x" * 41}, "40"),
        ({"participants": ["Ana", "ana "]}, "Já tem alguém"),
        ({"participants": ["Ana", ""]}, "Informe o nome"),
        ({"participants": ["x" * 41]}, "40"),
        ({"participants": [f"P{i}" for i in range(101)]}, "100"),
        ({"budget_min_cents": 9000, "budget_max_cents": 5000}, "mínimo"),
        ({"budget_min_cents": -1}, "valor"),
        ({"event_at": _iso(soon - timedelta(days=3))}, "já passou"),
        ({"event_at": _iso(soon + timedelta(days=400))}, "um ano"),
        ({"event_at": "amanhã"}, "data válida"),
        ({"event_at": "2026-12-24T20:00:00"}, "data válida"),
        ({"exclusions": [[0, 0]]}, "restrições"),
        ({"exclusions": [[0, 9]]}, "restrições"),
    ]
    for override, message in cases:
        body = {"name": "Família", "participants": ["Ana", "Bia", "Caio"]}
        body.update(override)
        response = client.post("/api/secret-santa/groups", json=body, headers=headers)
        assert response.status_code == 400, (override, response.text)
        assert message in response.json()["detail"], (override, response.json())


def test_event_time_zone_is_stored_in_utc(client):
    headers, _ = _auth(client)
    local = (datetime.now(timezone.utc) + timedelta(days=10)).astimezone(timezone(timedelta(hours=-3)))
    group = _create(client, headers, event_at=local.replace(microsecond=0).isoformat())
    assert group["event_at"].endswith("+00:00")
    assert datetime.fromisoformat(group["event_at"]) == local.replace(microsecond=0)


def test_groups_need_an_account_and_stay_private(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    assert client.get("/api/secret-santa/groups").status_code == 401
    other, _ = _auth(client, "bia@example.com")
    assert client.get(f"/api/secret-santa/groups/{group['id']}", headers=other).status_code == 404
    assert client.get("/api/secret-santa/groups", headers=other).json() == {"groups": []}


def test_expired_group_is_gone(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
    _db_execute("UPDATE events SET delete_after = ? WHERE id = ?", (past, group["id"]))
    response = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers)
    assert response.status_code == 404
    assert response.json()["detail"] == "Grupo não encontrado."
    assert client.get("/api/secret-santa/groups", headers=headers).json() == {"groups": []}


def test_secret_santa_models_are_in_openapi():
    from app.main import app

    schema = app.openapi()
    paths = schema["paths"]
    create = paths["/api/secret-santa/groups"]["post"]["responses"]["201"]["content"]["application/json"]
    assert create["schema"] == {"$ref": "#/components/schemas/OrganizerGroup"}
    group = schema["components"]["schemas"]["OrganizerGroup"]["properties"]
    assert "participants" in group and "delete_after" in group
    person = schema["components"]["schemas"]["OrganizerParticipant"]["properties"]
    assert set(person) == {"id", "name", "claimed", "viewed", "has_wishlist", "is_me"}
    # Two models with one name get module-prefixed names, which would rename an existing schema.
    assert not [name for name in schema["components"]["schemas"] if name.startswith("app__")]
    assert "/api/secret-santa/{slug}/items/{item_id}/image" not in paths


def test_migration_016_upgrades_and_downgrades(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("WISHLY_DB", raising=False)
    path = tmp_path / "santa.db"
    monkeypatch.setenv("QUERO_DB", str(path))
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    santa_tables = {"santa_groups", "santa_participants", "santa_exclusions", "santa_assignments", "santa_wishes"}

    def tables():
        with sqlite3.connect(path) as conn:
            return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    command.upgrade(cfg, "head")
    assert santa_tables <= tables()
    command.downgrade(cfg, "015_account_profile")
    assert not santa_tables & tables()
    command.upgrade(cfg, "head")
    assert santa_tables <= tables()


def test_migration_021_moves_groups_into_events_and_keeps_everything_inside(tmp_path, monkeypatch):
    """The SQLite batch step rebuilds `santa_groups`; no participant, wish or pair may go with it."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("WISHLY_DB", raising=False)
    path = tmp_path / "events.db"
    monkeypatch.setenv("QUERO_DB", str(path))
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    command.upgrade(cfg, "020_outbound_clicks")

    now = "2026-12-01T10:00:00+00:00"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO users (id, email, password_hash, created_at) VALUES ('u1', 'ana@example.com', 'x', ?)", (now,)
        )
        conn.execute(
            """
            INSERT INTO santa_groups (id, owner_id, slug, name, event_at, status, draw_version, delete_after,
                                      created_at, updated_at)
            VALUES ('g1', 'u1', 'AbCdEfGh2345', 'Natal', '2026-12-24T20:00:00+00:00', 'drawn', 1,
                    '2027-02-22T20:00:00+00:00', ?, ?)
            """,
            (now, now),
        )
        for person in ("p1", "p2", "p3"):
            conn.execute(
                "INSERT INTO santa_participants (id, group_id, name, name_key, created_at) VALUES (?, 'g1', ?, ?, ?)",
                (person, person, person, now),
            )
        conn.execute("INSERT INTO santa_exclusions (group_id, giver_id, receiver_id) VALUES ('g1', 'p1', 'p2')")
        for giver, receiver in (("p1", "p3"), ("p3", "p2"), ("p2", "p1")):
            conn.execute(
                "INSERT INTO santa_assignments (group_id, draw_version, giver_id, receiver_id) VALUES ('g1', 1, ?, ?)",
                (giver, receiver),
            )
        conn.execute(
            "INSERT INTO santa_wishes (id, participant_id, title, created_at) VALUES ('w1', 'p1', 'Livro', ?)", (now,)
        )

    def counts():
        with sqlite3.connect(path) as conn:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in (
                    "santa_groups",
                    "santa_participants",
                    "santa_exclusions",
                    "santa_assignments",
                    "santa_wishes",
                )
            }

    before = counts()
    command.upgrade(cfg, "head")
    assert counts() == before
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        event = dict(conn.execute("SELECT * FROM events").fetchone())
        columns = {row[1] for row in conn.execute("PRAGMA table_info(santa_groups)")}
        foreign = conn.execute("PRAGMA foreign_key_list(santa_groups)").fetchall()
    assert event == {
        "id": "g1",
        "kind": "secret_santa",
        "category": None,
        "custom_label": None,
        "owner_id": "u1",
        "title": "Natal",
        "starts_at": "2026-12-24T20:00:00+00:00",
        "delete_after": "2027-02-22T20:00:00+00:00",
        "created_at": now,
        "updated_at": now,
    }
    assert not columns & {"owner_id", "name", "event_at", "delete_after", "created_at"}
    assert [(row["table"], row["from"], row["on_delete"]) for row in foreign] == [("events", "id", "CASCADE")]

    command.downgrade(cfg, "020_outbound_clicks")
    assert counts() == before
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        group = dict(
            conn.execute("SELECT owner_id, name, event_at, delete_after, created_at FROM santa_groups").fetchone()
        )
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert group == {
        "owner_id": "u1",
        "name": "Natal",
        "event_at": "2026-12-24T20:00:00+00:00",
        "delete_after": "2027-02-22T20:00:00+00:00",
        "created_at": now,
    }
    assert "events" not in tables


def test_deleting_a_group_or_its_owner_takes_the_event_and_everything_in_it(client):
    from app import db

    headers, _ = _auth(client)
    group = _create(client, headers)
    with db.connect() as conn:
        assert conn.execute("SELECT kind FROM events WHERE id = ?", (group["id"],)).fetchone()["kind"] == "secret_santa"
    assert client.delete(f"/api/secret-santa/groups/{group['id']}", headers=headers).status_code == 204
    with db.connect() as conn:
        for table, column in (("events", "id"), ("santa_groups", "id"), ("santa_participants", "group_id")):
            assert (
                conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?", (group["id"],)).fetchone()["n"]
                == 0
            )


# --- Editing ---


def _ids(group):
    return {p["name"]: p["id"] for p in group["participants"]}


def test_edit_group_fields_and_recompute_delete_after(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    event = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    url = f"/api/secret-santa/groups/{group['id']}"
    changed = client.patch(
        url,
        json={"name": "Firma", "event_at": event, "budget_max_cents": 8000, "allow_self_join": False},
        headers=headers,
    ).json()
    assert changed["name"] == "Firma"
    assert changed["event_at"] == event
    assert changed["delete_after"] == delete_after(event, group["created_at"])
    assert changed["budget_max_cents"] == 8000 and changed["budget_min_cents"] is None
    assert changed["allow_self_join"] is False

    bad = client.patch(url, json={"budget_min_cents": 9000}, headers=headers)
    assert bad.status_code == 400

    cleared = client.patch(url, json={"event_at": None}, headers=headers).json()
    assert cleared["event_at"] is None
    assert cleared["delete_after"] == delete_after(None, group["created_at"])
    assert cleared["name"] == "Firma"


def test_add_rename_and_remove_people(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    base = f"/api/secret-santa/groups/{group['id']}/participants"
    added = client.post(base, json={"name": "  Zeca  "}, headers=headers)
    assert added.status_code == 201
    assert "Zeca" in _ids(added.json())

    duplicate = client.post(base, json={"name": "zeca"}, headers=headers)
    assert duplicate.status_code == 409

    zeca = _ids(added.json())["Zeca"]
    renamed = client.patch(f"{base}/{zeca}", json={"name": "José"}, headers=headers).json()
    assert "José" in _ids(renamed) and "Zeca" not in _ids(renamed)
    taken = client.patch(f"{base}/{zeca}", json={"name": "ana"}, headers=headers)
    assert taken.status_code == 409

    removed = client.delete(f"{base}/{zeca}", headers=headers).json()
    assert "José" not in _ids(removed)
    assert client.delete(f"{base}/{zeca}", headers=headers).status_code == 404


def test_group_is_capped_at_one_hundred(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=[f"P{i}" for i in range(100)])
    response = client.post(
        f"/api/secret-santa/groups/{group['id']}/participants", json={"name": "Mais um"}, headers=headers
    )
    assert response.status_code == 409


def test_replace_exclusions(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    ids = _ids(group)
    url = f"/api/secret-santa/groups/{group['id']}/exclusions"
    pairs = [[ids["Ana"], ids["Bia"]], [ids["Bia"], ids["Ana"]]]
    saved = client.put(url, json={"pairs": pairs}, headers=headers).json()
    assert {(e["giver_id"], e["receiver_id"]) for e in saved["exclusions"]} == {tuple(p) for p in pairs}

    other_headers, _ = _auth(client, "bia@example.com")
    other = _create(client, other_headers)
    foreign = _ids(other)["Ana"]
    bad = client.put(url, json={"pairs": [[ids["Ana"], foreign]]}, headers=headers)
    assert bad.status_code == 400
    assert client.put(url, json={"pairs": [[ids["Ana"], ids["Ana"]]]}, headers=headers).status_code == 400

    # Removing a person removes their exclusions.
    after = client.delete(f"/api/secret-santa/groups/{group['id']}/participants/{ids['Bia']}", headers=headers)
    assert after.json()["exclusions"] == []


def test_people_and_exclusions_are_locked_after_the_draw(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    _db_execute("UPDATE santa_groups SET status = 'drawn', draw_version = 1 WHERE id = ?", (group["id"],))
    base = f"/api/secret-santa/groups/{group['id']}"
    ana = _ids(group)["Ana"]
    assert client.post(f"{base}/participants", json={"name": "Zeca"}, headers=headers).status_code == 409
    assert client.delete(f"{base}/participants/{ana}", headers=headers).status_code == 409
    assert client.put(f"{base}/exclusions", json={"pairs": []}, headers=headers).status_code == 409
    # Fixing a typo in a name or changing the date still works.
    assert client.patch(f"{base}/participants/{ana}", json={"name": "Ana Paula"}, headers=headers).status_code == 200
    assert client.patch(base, json={"name": "Outro nome"}, headers=headers).status_code == 200


def test_delete_group_cascades(client):
    headers, _ = _auth(client)
    group = _create(client, headers, exclusions=[[0, 1]])
    other, _ = _auth(client, "bia@example.com")
    assert client.delete(f"/api/secret-santa/groups/{group['id']}", headers=other).status_code == 404
    assert client.delete(f"/api/secret-santa/groups/{group['id']}", headers=headers).status_code == 204
    from app import db

    with db.connect() as conn:
        for table in ("santa_participants", "santa_exclusions"):
            row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            assert row["n"] == 0, table
    assert client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).status_code == 404


# --- Drawing ---


def _pairs(group_id):
    from app import db

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT draw_version, giver_id, receiver_id FROM santa_assignments WHERE group_id = ?", (group_id,)
        ).fetchall()
    return [(row["draw_version"], row["giver_id"], row["receiver_id"]) for row in rows]


def _draw(client, headers, group, *, redo=False, version=None):
    expected = group["draw_version"] if version is None else version
    return client.post(
        f"/api/secret-santa/groups/{group['id']}/draw",
        json={"expected_version": expected, "redo": redo},
        headers=headers,
    )


def test_draw_once_per_version(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    first = _draw(client, headers, group)
    assert first.status_code == 200, first.text
    drawn = first.json()
    assert drawn["status"] == "drawn" and drawn["draw_version"] == 1 and drawn["drawn_at"]
    assert not _keys(drawn) & SECRET_KEYS

    again = _draw(client, headers, group)
    assert again.status_code == 409
    assert again.json()["detail"] == "O sorteio já foi feito. Atualize a página."
    pairs = _pairs(group["id"])
    assert len(pairs) == 5 and {version for version, _, _ in pairs} == {1}
    assert sorted(giver for _, giver, _ in pairs) == sorted(p["id"] for p in group["participants"])
    assert all(giver != receiver for _, giver, receiver in pairs)


def test_redraw_replaces_the_pairs(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    drawn = _draw(client, headers, group).json()
    # Without `redo`, a drawn group refuses.
    assert _draw(client, headers, drawn).status_code == 409
    redone = _draw(client, headers, drawn, redo=True)
    assert redone.status_code == 200
    assert redone.json()["draw_version"] == 2
    assert {version for version, _, _ in _pairs(group["id"])} == {2}
    assert len(_pairs(group["id"])) == 5


def test_draw_respects_exclusions(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=NAMES[:4], exclusions=[[0, 1], [1, 0], [2, 3], [3, 2]])
    ids = _ids(group)
    for _ in range(5):
        group = _draw(client, headers, group, redo=group["status"] == "drawn").json()
        pairs = {(giver, receiver) for _, giver, receiver in _pairs(group["id"])}
        assert (ids["Ana"], ids["Bia"]) not in pairs and (ids["Bia"], ids["Ana"]) not in pairs
        assert (ids["Caio"], ids["Duda"]) not in pairs and (ids["Duda"], ids["Caio"]) not in pairs


def test_impossible_draw_names_the_person(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=["Ana", "Bia", "Caio"], exclusions=[[0, 1], [0, 2]])
    response = _draw(client, headers, group)
    assert response.status_code == 400
    assert response.json()["detail"] == "Ana não pode tirar ninguém. Tire uma restrição."
    assert _pairs(group["id"]) == []
    assert client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).json()["status"] == "draft"


def test_relaxed_draw_is_reported(client):
    headers, _ = _auth(client)
    # Ana can only give to Bia and Bia only to Ana: a direct swap is unavoidable.
    group = _create(
        client,
        headers,
        participants=["Ana", "Bia", "Caio", "Duda"],
        exclusions=[[0, 2], [0, 3], [1, 2], [1, 3]],
        avoid_reciprocal=True,
    )
    drawn = _draw(client, headers, group).json()
    assert drawn["relaxed"] is True


def test_draw_needs_three_people(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=["Ana", "Bia"])
    response = _draw(client, headers, group)
    assert response.status_code == 400
    assert response.json()["detail"] == "Chame pelo menos 3 pessoas para sortear."


def test_reopen_clears_pairs_and_allows_editing(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    drawn = _draw(client, headers, group).json()
    url = f"/api/secret-santa/groups/{group['id']}"
    reopened = client.post(f"{url}/reopen", headers=headers)
    assert reopened.status_code == 200
    body = reopened.json()
    assert body["status"] == "draft" and body["draw_version"] == drawn["draw_version"] and not body["relaxed"]
    assert _pairs(group["id"]) == []
    assert client.post(f"{url}/reopen", headers=headers).status_code == 409
    assert client.post(f"{url}/participants", json={"name": "Zeca"}, headers=headers).status_code == 201
    again = _draw(client, headers, body)
    assert again.status_code == 200 and again.json()["draw_version"] == 2


def test_draw_is_only_for_the_owner(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    other, _ = _auth(client, "bia@example.com")
    assert _draw(client, other, group).status_code == 404
    assert client.post(f"/api/secret-santa/groups/{group['id']}/reopen", headers=other).status_code == 404


# --- Participants ---


def _claim(client, group, name):
    person = _ids(group)[name]
    response = client.post(f"/api/secret-santa/{group['slug']}/claim", json={"participant_id": person})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _me(client, slug, token):
    return client.get(f"/api/secret-santa/{slug}/me", headers={"X-Participant-Token": token})


def test_public_view_has_names_but_no_secrets(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    view = client.get(f"/api/secret-santa/{group['slug']}")
    assert view.status_code == 200
    body = view.json()
    assert body["name"] == "Família" and body["status"] == "draft" and body["allow_self_join"] is True
    assert [p["name"] for p in body["participants"]] == sorted(NAMES[:5], key=str.casefold)
    assert not _keys(body) & SECRET_KEYS
    assert "id" not in body and "owner_id" not in body
    assert client.get("/api/secret-santa/ZZZZZZZZZZZZ").status_code == 404
    assert client.get("/api/secret-santa/curto").status_code == 404


def test_claim_once_and_see_the_result_after_the_draw(client, caplog):
    headers, _ = _auth(client)
    group = _create(client, headers)
    token = _claim(client, group, "Ana")
    again = client.post(f"/api/secret-santa/{group['slug']}/claim", json={"participant_id": _ids(group)["Ana"]})
    assert again.status_code == 409
    assert again.json()["detail"] == "Alguém acabou de escolher esse nome."

    view = client.get(f"/api/secret-santa/{group['slug']}").json()
    assert {p["name"]: p["claimed"] for p in view["participants"]}["Ana"] is True
    assert token not in str(view)

    before = _me(client, group["slug"], token).json()
    assert before["me"]["name"] == "Ana" and before["receiver"] is None and before["viewed"] is False

    drawn = _draw(client, headers, group).json()
    after = _me(client, group["slug"], token).json()
    pairs = {giver: receiver for _, giver, receiver in _pairs(group["id"])}
    names = {p["id"]: p["name"] for p in drawn["participants"]}
    assert after["receiver"]["name"] == names[pairs[_ids(group)["Ana"]]]
    assert after["group"]["status"] == "drawn"

    organizer = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).json()
    ana = next(p for p in organizer["participants"] if p["name"] == "Ana")
    assert ana["claimed"] is True and ana["viewed"] is False
    seen = client.post(f"/api/secret-santa/{group['slug']}/me/viewed", headers={"X-Participant-Token": token})
    assert seen.status_code == 200 and seen.json()["viewed"] is True
    organizer = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).json()
    assert next(p for p in organizer["participants"] if p["name"] == "Ana")["viewed"] is True
    assert not _keys(organizer) & SECRET_KEYS
    assert all(token not in record.getMessage() for record in caplog.records)


def test_redraw_shows_the_notice_only_to_who_saw_the_old_one(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    ana = _claim(client, group, "Ana")
    bia = _claim(client, group, "Bia")
    drawn = _draw(client, headers, group).json()
    client.post(f"/api/secret-santa/{group['slug']}/me/viewed", headers={"X-Participant-Token": ana})
    _draw(client, headers, drawn, redo=True)
    assert _me(client, group["slug"], ana).json()["seen_previous_version"] is True
    assert _me(client, group["slug"], ana).json()["viewed"] is False
    assert _me(client, group["slug"], bia).json()["seen_previous_version"] is False


def test_bad_or_released_tokens_are_refused(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    token = _claim(client, group, "Ana")
    assert _me(client, group["slug"], "nao-existe").status_code == 403
    assert client.get(f"/api/secret-santa/{group['slug']}/me").status_code == 403

    other = _create(client, headers, name="Outro")
    # A token from another group does not open this one.
    assert _me(client, other["slug"], token).status_code == 403

    released = client.post(
        f"/api/secret-santa/groups/{group['id']}/participants/{_ids(group)['Ana']}/release", headers=headers
    )
    assert released.status_code == 200
    assert next(p for p in released.json()["participants"] if p["name"] == "Ana")["claimed"] is False
    refused = _me(client, group["slug"], token)
    assert refused.status_code == 403
    assert refused.json()["detail"] == "Seu nome foi liberado. Escolha de novo."
    # The name can be picked again.
    assert _claim(client, group, "Ana") != token


def test_join_by_link(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    url = f"/api/secret-santa/{group['slug']}/join"
    joined = client.post(url, json={"name": "Zeca"})
    assert joined.status_code == 201
    me = _me(client, group["slug"], joined.json()["token"]).json()
    assert me["me"]["name"] == "Zeca"
    assert client.post(url, json={"name": "ana"}).status_code == 409
    assert client.post(url, json={"name": ""}).status_code == 400

    client.patch(f"/api/secret-santa/groups/{group['id']}", json={"allow_self_join": False}, headers=headers)
    closed = client.post(url, json={"name": "Lia"})
    assert closed.status_code == 409
    assert client.get(f"/api/secret-santa/{group['slug']}").json()["allow_self_join"] is False


def test_join_after_the_draw_or_when_full(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    _draw(client, headers, group)
    after = client.post(f"/api/secret-santa/{group['slug']}/join", json={"name": "Zeca"})
    assert after.status_code == 409
    assert after.json()["detail"] == "O sorteio já saiu. Peça para o organizador incluir você."

    full = _create(client, headers, name="Cheio", participants=[f"P{i}" for i in range(100)])
    response = client.post(f"/api/secret-santa/{full['slug']}/join", json={"name": "Zeca"})
    assert response.status_code == 409
    assert response.json()["detail"] == "O grupo está cheio. Avise o organizador."


def test_viewed_needs_a_draw_and_expired_group_is_gone(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    token = _claim(client, group, "Ana")
    early = client.post(f"/api/secret-santa/{group['slug']}/me/viewed", headers={"X-Participant-Token": token})
    assert early.status_code == 409
    past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
    _db_execute("UPDATE events SET delete_after = ? WHERE id = ?", (past, group["id"]))
    assert client.get(f"/api/secret-santa/{group['slug']}").status_code == 404
    assert _me(client, group["slug"], token).status_code == 404


def test_only_the_digest_of_the_token_is_stored(client):
    import hashlib

    headers, _ = _auth(client)
    group = _create(client, headers)
    token = _claim(client, group, "Ana")
    from app import db

    with db.connect() as conn:
        row = conn.execute("SELECT token_hash FROM santa_participants WHERE name = 'Ana'").fetchone()
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()


# --- Wishes ---


def _wish_url(group):
    return f"/api/secret-santa/{group['slug']}/me/wishes"


def test_wishes_crud_and_the_drawer_sees_them(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=["Ana", "Bia", "Caio"])
    tokens = {name: _claim(client, group, name) for name in ("Ana", "Bia", "Caio")}
    ana = {"X-Participant-Token": tokens["Ana"]}
    url = _wish_url(group)
    first = client.post(
        url, json={"title": "Livro", "url": "https://loja.example/livro", "price_cents": 4990}, headers=ana
    )
    assert first.status_code == 201
    client.post(url, json={"title": "Caneca"}, headers=ana)
    listed = client.post(url, json={"title": "Meia", "price_cents": 1500}, headers=ana).json()["wishes"]
    assert [w["title"] for w in listed] == ["Livro", "Caneca", "Meia"]

    caneca = listed[1]["id"]
    edited = client.patch(f"{url}/{caneca}", json={"url": "http://loja.example/caneca"}, headers=ana).json()
    assert edited["wishes"][1] == {
        "id": caneca,
        "title": "Caneca",
        "url": "http://loja.example/caneca",
        "price_cents": None,
        # No affiliate code configured: the link a click opens is the saved one.
        "buy_url": "http://loja.example/caneca",
    }
    removed = client.delete(f"{url}/{listed[2]['id']}", headers=ana).json()
    assert [w["title"] for w in removed["wishes"]] == ["Livro", "Caneca"]

    organizer = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).json()
    assert {p["name"]: p["has_wishlist"] for p in organizer["participants"]} == {
        "Ana": True,
        "Bia": False,
        "Caio": False,
    }

    # Nobody sees Ana's wishes before the draw; after it, only who drew her.
    for name in ("Bia", "Caio"):
        assert _me(client, group["slug"], tokens[name]).json()["receiver"] is None
    _draw(client, headers, group)
    drawer = next(
        name for name in ("Bia", "Caio") if _me(client, group["slug"], tokens[name]).json()["receiver"]["name"] == "Ana"
    )
    receiver = _me(client, group["slug"], tokens[drawer]).json()["receiver"]
    assert [w["title"] for w in receiver["wishes"]] == ["Livro", "Caneca"]
    assert _me(client, group["slug"], tokens["Ana"]).json()["me"]["wishes"][0]["title"] == "Livro"


def test_wish_validation(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    ana = {"X-Participant-Token": _claim(client, group, "Ana")}
    url = _wish_url(group)
    for body in (
        {"title": ""},
        {"title": "x" * 81},
        {"title": "Livro", "url": "javascript:alert(1)"},
        {"title": "Livro", "url": "ftp://loja.example"},
        {"title": "Livro", "url": "https://"},
        {"title": "Livro", "url": "https://loja.example/" + "a" * 2000},
        {"title": "Livro", "price_cents": -1},
        {"title": "Livro", "price_cents": 10_000_001},
    ):
        assert client.post(url, json=body, headers=ana).status_code == 400, body
    for index in range(30):
        assert client.post(url, json={"title": f"Item {index}"}, headers=ana).status_code == 201
    full = client.post(url, json={"title": "Mais um"}, headers=ana)
    assert full.status_code == 409
    assert full.json()["detail"] == "Você chegou ao limite de 30 itens."


def test_wishes_belong_to_their_owner(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    ana = {"X-Participant-Token": _claim(client, group, "Ana")}
    bia = {"X-Participant-Token": _claim(client, group, "Bia")}
    url = _wish_url(group)
    wish = client.post(url, json={"title": "Livro"}, headers=ana).json()["wishes"][0]["id"]
    assert client.patch(f"{url}/{wish}", json={"title": "Roubado"}, headers=bia).status_code == 404
    assert client.delete(f"{url}/{wish}", headers=bia).status_code == 404
    assert client.get(url).status_code == 403

    # Removing the person removes their wishes.
    client.post(f"/api/secret-santa/groups/{group['id']}/participants/{_ids(group)['Ana']}/release", headers=headers)
    client.delete(f"/api/secret-santa/groups/{group['id']}/participants/{_ids(group)['Ana']}", headers=headers)
    from app import db

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM santa_wishes").fetchone()["n"] == 0


# --- Linked Wishly list ---


def _list_with_items(user_id, name="Casa nova"):
    from app import db

    found = db.create_list(user_id, name)
    items = [
        db.insert_item(
            found["id"],
            {
                "name": title,
                "url": f"https://loja.example/{index}",
                "image_url": f"https://img.loja.example/{index}.jpg",
                "price": price,
                "currency": "BRL",
                "status": "ok",
            },
        )
        for index, (title, price) in enumerate([("Panela", 199.9), ("Toalha", 59.0), ("Vaso", 80.0)])
    ]
    _db_execute("UPDATE items SET purchased = 1 WHERE id = ?", (items[2]["id"],))
    return found, items


def _drawer_of(client, group, tokens, name):
    for other, token in tokens.items():
        receiver = _me(client, group["slug"], token).json()["receiver"]
        if receiver and receiver["name"] == name:
            return other
    raise AssertionError(name)


def test_link_a_wishly_list_and_the_drawer_sees_it_with_photos(client, monkeypatch):
    organizer, _ = _auth(client)
    group = _create(client, organizer, participants=["Ana", "Bia", "Caio"])
    tokens = {name: _claim(client, group, name) for name in ("Ana", "Bia", "Caio")}
    ana_headers, ana_user = _auth(client, "ana.lista@example.com")
    found, items = _list_with_items(ana_user["id"])

    url = f"/api/secret-santa/{group['slug']}/me/list"
    linked = client.put(url, json={"participant_token": tokens["Ana"], "list_id": found["id"]}, headers=ana_headers)
    assert linked.status_code == 200, linked.text
    me = linked.json()["me"]
    assert me["list_id"] == found["id"]
    assert me["list"]["name"] == "Casa nova"
    assert [item["name"] for item in me["list"]["items"]] == ["Panela", "Toalha"]

    organizer_view = client.get(f"/api/secret-santa/groups/{group['id']}", headers=organizer).json()
    assert {p["name"]: p["has_wishlist"] for p in organizer_view["participants"]}["Ana"] is True

    _draw(client, organizer, group)
    drawer = _drawer_of(client, group, tokens, "Ana")
    receiver = _me(client, group["slug"], tokens[drawer]).json()["receiver"]
    shown = receiver["list"]["items"]
    assert [(item["name"], item["price"], item["currency"]) for item in shown] == [
        ("Panela", 199.9, "BRL"),
        ("Toalha", 59.0, "BRL"),
    ]
    assert not {"reserved", "reserved_label", "purchased", "reserved_by"} & _keys(receiver)

    monkeypatch.setattr(
        "app.main.fetch_image", lambda url, referer=None, timeout=15.0: (b"\xff\xd8\xffjpeg", "image/jpeg")
    )
    monkeypatch.setattr("app.main._image_cache", __import__("collections").OrderedDict())
    photo = client.get(shown[0]["image"])
    assert photo.status_code == 200 and photo.content.startswith(b"\xff\xd8\xff")

    base, _, query = shown[0]["image"].partition("?")
    assert client.get(base + "?" + query.replace("sig=", "sig=0")).status_code == 404
    assert client.get(base).status_code == 404
    other_item = shown[0]["image"].replace(items[0]["id"], items[2]["id"])
    assert client.get(other_item).status_code == 404


def test_only_own_lists_can_be_linked(client):
    organizer, _ = _auth(client)
    group = _create(client, organizer)
    token = _claim(client, group, "Ana")
    ana_headers, ana_user = _auth(client, "ana.lista@example.com")
    bia_headers, bia_user = _auth(client, "bia.lista@example.com")
    bias_list, _ = _list_with_items(bia_user["id"], "Da Bia")
    url = f"/api/secret-santa/{group['slug']}/me/list"

    assert (
        client.put(url, json={"participant_token": token, "list_id": bias_list["id"]}, headers=ana_headers).status_code
        == 404
    )
    _db_execute(
        "INSERT INTO list_members (id, list_id, user_id, role, created_at) VALUES ('m-1', ?, ?, 'editor', '2026-01-01')",
        (bias_list["id"], ana_user["id"]),
    )
    assert (
        client.put(url, json={"participant_token": token, "list_id": bias_list["id"]}, headers=ana_headers).status_code
        == 404
    )
    # Without a Wishly session, or with someone else's participant token.
    assert client.put(url, json={"participant_token": token, "list_id": bias_list["id"]}).status_code == 401
    assert (
        client.put(
            url, json={"participant_token": "errado", "list_id": bias_list["id"]}, headers=bia_headers
        ).status_code
        == 403
    )


def test_unlink_release_and_deleted_list(client):
    organizer, _ = _auth(client)
    group = _create(client, organizer)
    token = _claim(client, group, "Ana")
    ana_headers, ana_user = _auth(client, "ana.lista@example.com")
    found, _ = _list_with_items(ana_user["id"])
    url = f"/api/secret-santa/{group['slug']}/me/list"
    body = {"participant_token": token, "list_id": found["id"]}

    client.put(url, json=body, headers=ana_headers)
    unlinked = client.delete(url, headers={"X-Participant-Token": token})
    assert unlinked.status_code == 200 and unlinked.json()["me"]["list"] is None

    client.put(url, json=body, headers=ana_headers)
    assert client.delete(f"/api/lists/{found['id']}", headers=ana_headers).status_code in {200, 204}
    assert _me(client, group["slug"], token).json()["me"]["list_id"] is None

    second, _ = _list_with_items(ana_user["id"], "Outra")
    client.put(url, json={"participant_token": token, "list_id": second["id"]}, headers=ana_headers)
    ana = _ids(group)["Ana"]
    client.post(f"/api/secret-santa/groups/{group['id']}/participants/{ana}/release", headers=organizer)
    from app import db

    with db.connect() as conn:
        row = conn.execute("SELECT wishlist_list_id FROM santa_participants WHERE id = ?", (ana,)).fetchone()
    assert row["wishlist_list_id"] is None


# --- E-mails ---


def test_personal_link_and_draw_notice_by_email(client):
    from outbox import last_link, mails

    headers, _ = _auth(client)
    event = _iso(datetime.now(timezone.utc) + timedelta(days=20))
    group = _create(client, headers, event_at=event, budget_max_cents=10000)
    tokens = {name: _claim(client, group, name) for name in NAMES[:5]}
    url = f"/api/secret-santa/{group['slug']}/me/email"
    ana = {"X-Participant-Token": tokens["Ana"]}

    refused = client.put(url, json={"email": "ana@pessoal.example"}, headers=ana)
    assert refused.status_code == 400
    assert refused.json()["detail"] == "Marque a opção para receber por e-mail."
    assert client.put(url, json={"email": "nao-e-email", "consent": True}, headers=ana).status_code == 400
    assert mails() == []

    saved = client.put(url, json={"email": "Ana@Pessoal.example", "consent": True}, headers=ana)
    assert saved.status_code == 200 and saved.json()["me"]["has_email"] is True
    link = last_link("ana@pessoal.example", kind="santa-link")
    assert link == f"https://wishly.example/g/{group['slug']}#p={tokens['Ana']}"
    sent = mails(kind="santa-link")[0]
    assert "serão apagados em" in sent["text"] and "60 dias depois do evento" in sent["text"]
    assert "até R$ 100,00" in sent["text"]

    client.put(
        url, json={"email": "bia@pessoal.example", "consent": True}, headers={"X-Participant-Token": tokens["Bia"]}
    )
    organizer_view = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).json()
    assert "pessoal.example" not in str(organizer_view)

    drawn = _draw(client, headers, group).json()
    notices = mails(kind="santa-drawn")
    assert sorted(m["to"] for m in notices) == ["ana@pessoal.example", "bia@pessoal.example"]
    names = set(NAMES[:5])
    for notice in notices:
        assert f"https://wishly.example/g/{group['slug']}" in notice["text"]
        assert "#p=" not in notice["text"]
        own = "Ana" if notice["to"].startswith("ana") else "Bia"
        # The notice greets the person but never names anyone else in the group.
        assert not [name for name in names - {own} if name in notice["text"] or name in notice["html"]]

    _draw(client, headers, drawn, redo=True)
    assert len(mails(kind="santa-drawn")) == 4
    assert not [m for m in mails() if m["to"] == "ana@example.com"]


def test_remove_email_and_release_clears_it(client):
    from outbox import mails

    headers, _ = _auth(client)
    group = _create(client, headers)
    tokens = {name: _claim(client, group, name) for name in ("Ana", "Bia")}
    url = f"/api/secret-santa/{group['slug']}/me/email"
    for name, token in tokens.items():
        client.put(
            url,
            json={"email": f"{name.lower()}@pessoal.example", "consent": True},
            headers={"X-Participant-Token": token},
        )

    removed = client.delete(url, headers={"X-Participant-Token": tokens["Ana"]})
    assert removed.json()["me"]["has_email"] is False
    client.post(f"/api/secret-santa/groups/{group['id']}/participants/{_ids(group)['Bia']}/release", headers=headers)
    from app import db

    with db.connect() as conn:
        rows = conn.execute("SELECT email, email_consent_at FROM santa_participants").fetchall()
    assert all(row["email"] is None and row["email_consent_at"] is None for row in rows)
    _draw(client, headers, group)
    assert mails(kind="santa-drawn") == []


def test_email_text_helpers():
    from app.rows import SantaGroup
    from app.santa_mail import budget_line, delete_notice, long_date

    def group(low=None, high=None) -> SantaGroup:
        return SantaGroup(
            id="g",
            owner_id="u",
            slug="s",
            name="Família",
            event_at=None,
            budget_min_cents=low,
            budget_max_cents=high,
            allow_self_join=True,
            avoid_reciprocal=False,
            status="draft",
            draw_version=0,
            relaxed=False,
            drawn_at=None,
            delete_after="2027-04-02T12:00:00+00:00",
            created_at="2026-12-03T12:00:00+00:00",
            updated_at="2026-12-03T12:00:00+00:00",
        )

    assert long_date("2027-02-09T02:00:00+00:00") == "8 de fevereiro de 2027"
    assert budget_line(group(5000, 123456)) == "R$ 50,00 a R$ 1.234,56"
    assert budget_line(group(5000)) == "a partir de R$ 50,00"
    assert budget_line(group()) is None
    assert delete_notice(group()).endswith("em 2 de abril de 2027 (120 dias depois da criação).")


# --- Cleanup ---


def test_cleanup_deletes_only_expired_groups(client, monkeypatch):
    headers, _ = _auth(client)
    old = _create(client, headers, name="Antigo", exclusions=[[0, 1]])
    keep = _create(client, headers, name="Atual")
    token = _claim(client, old, "Ana")
    client.post(
        f"/api/secret-santa/{old['slug']}/me/wishes", json={"title": "Livro"}, headers={"X-Participant-Token": token}
    )
    _draw(client, headers, old)
    past = _iso(datetime.now(timezone.utc) - timedelta(days=1))
    _db_execute("UPDATE events SET delete_after = ? WHERE id = ?", (past, old["id"]))

    url = "/api/cron/santa-cleanup"
    monkeypatch.delenv("WISHLY_CRON_SECRET", raising=False)
    assert client.post(url, headers={"X-Cron-Secret": "x"}).status_code == 404
    monkeypatch.setenv("WISHLY_CRON_SECRET", "segredo-do-cron")
    assert client.post(url, headers={"X-Cron-Secret": "errado"}).status_code == 401
    assert client.post(url).status_code == 401
    done = client.post(url, headers={"X-Cron-Secret": "segredo-do-cron"})
    assert done.status_code == 200 and done.json() == {"deleted": 1}

    from app import db

    with db.connect() as conn:
        assert [row["id"] for row in conn.execute("SELECT id FROM santa_groups").fetchall()] == [keep["id"]]
        for table in ("santa_exclusions", "santa_assignments", "santa_wishes"):
            assert conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0, table
        people = conn.execute("SELECT COUNT(*) AS n FROM santa_participants WHERE group_id = ?", (old["id"],))
        assert people.fetchone()["n"] == 0
    assert client.post(url, headers={"X-Cron-Secret": "segredo-do-cron"}).json() == {"deleted": 0}


# --- The organizer taking part ---


def test_organizer_can_be_in_the_group_from_the_start(client):
    headers, user = _auth(client)
    group = _create(client, headers, participants=["Olga", "Bia", "Caio"], organizer_index=0)
    olga = next(p for p in group["participants"] if p["name"] == "Olga")
    assert olga["is_me"] is True and olga["claimed"] is True
    assert all(not p["is_me"] for p in group["participants"] if p["name"] != "Olga")
    listed = client.get("/api/secret-santa/groups", headers=headers).json()["groups"][0]
    assert (listed["joined"], listed["total"]) == (1, 3)

    from app import db

    with db.connect() as conn:
        row = conn.execute("SELECT user_id, token_hash FROM santa_participants WHERE id = ?", (olga["id"],)).fetchone()
    assert row["user_id"] == user["id"] and row["token_hash"] is None

    public = client.get(f"/api/secret-santa/{group['slug']}").json()
    assert {p["name"]: p["claimed"] for p in public["participants"]}["Olga"] is True
    assert "is_me" not in str(public) and "user_id" not in str(public)
    taken = client.post(f"/api/secret-santa/{group['slug']}/claim", json={"participant_id": olga["id"]})
    assert taken.status_code == 409

    released = client.post(f"/api/secret-santa/groups/{group['id']}/participants/{olga['id']}/release", headers=headers)
    person = next(p for p in released.json()["participants"] if p["name"] == "Olga")
    assert person["is_me"] is False and person["claimed"] is False


def test_organizer_index_must_be_in_the_list(client):
    headers, _ = _auth(client)
    for index in (3, -1):
        response = client.post(
            "/api/secret-santa/groups",
            json={"name": "Família", "participants": ["Ana", "Bia", "Caio"], "organizer_index": index},
            headers=headers,
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Escolha você entre as pessoas do grupo."


def test_migration_017_upgrades_and_downgrades(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("WISHLY_DB", raising=False)
    path = tmp_path / "santa17.db"
    monkeypatch.setenv("QUERO_DB", str(path))
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))

    def columns():
        with sqlite3.connect(path) as conn:
            return [row[1] for row in conn.execute("PRAGMA table_info(santa_participants)")]

    command.upgrade(cfg, "head")
    assert "user_id" in columns()
    command.downgrade(cfg, "016_secret_santa")
    assert "user_id" not in columns()
    command.upgrade(cfg, "head")
    assert "user_id" in columns()


def test_organizer_says_which_person_they_are(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    ids = _ids(group)
    url = f"/api/secret-santa/groups/{group['id']}/me"

    def mine(body):
        return [p["name"] for p in body["participants"] if p["is_me"]]

    tied = client.put(url, json={"participant_id": ids["Ana"]}, headers=headers)
    assert tied.status_code == 200 and mine(tied.json()) == ["Ana"]
    assert next(p for p in tied.json()["participants"] if p["name"] == "Ana")["claimed"] is True
    again = client.put(url, json={"participant_id": ids["Ana"]}, headers=headers)
    assert again.status_code == 200 and mine(again.json()) == ["Ana"]

    moved = client.put(url, json={"participant_id": ids["Caio"]}, headers=headers).json()
    assert mine(moved) == ["Caio"]
    assert next(p for p in moved["participants"] if p["name"] == "Ana")["claimed"] is False

    _claim(client, group, "Bia")
    refused = client.put(url, json={"participant_id": ids["Bia"]}, headers=headers)
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Essa pessoa já entrou pelo link. Se for você, libere o nome antes."

    _draw(client, headers, group)
    untied = client.put(url, json={"participant_id": None}, headers=headers).json()
    assert mine(untied) == []
    assert next(p for p in untied["participants"] if p["name"] == "Caio")["claimed"] is False
    assert not _keys(untied) & SECRET_KEYS

    assert client.put(url, json={"participant_id": "nao-existe"}, headers=headers).status_code == 404
    other, _ = _auth(client, "bia@example.com")
    assert client.put(url, json={"participant_id": ids["Duda"]}, headers=other).status_code == 404


def test_the_tied_account_opens_its_own_part_without_a_token(client):
    from outbox import mails

    headers, user = _auth(client)
    group = _create(client, headers, participants=["Olga", "Bia", "Caio"], organizer_index=0)
    slug = group["slug"]
    me = client.get(f"/api/secret-santa/{slug}/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["me"]["name"] == "Olga" and me.json()["via_account"] is True
    assert me.json()["receiver"] is None

    added = client.post(f"/api/secret-santa/{slug}/me/wishes", json={"title": "Livro"}, headers=headers)
    assert added.status_code == 201
    wish = added.json()["wishes"][0]["id"]
    assert (
        client.patch(
            f"/api/secret-santa/{slug}/me/wishes/{wish}", json={"title": "Livro novo"}, headers=headers
        ).status_code
        == 200
    )

    email = client.put(
        f"/api/secret-santa/{slug}/me/email", json={"email": "olga@pessoal.example", "consent": True}, headers=headers
    )
    assert email.status_code == 409
    assert email.json()["detail"] == "Você entra pela sua conta do Wishly."

    from app import db

    found = db.create_list(user["id"], "Minha")
    linked = client.put(f"/api/secret-santa/{slug}/me/list", json={"list_id": found["id"]}, headers=headers)
    assert linked.status_code == 200 and linked.json()["me"]["list"]["name"] == "Minha"

    drawn = _draw(client, headers, group).json()
    after = client.get(f"/api/secret-santa/{slug}/me", headers=headers).json()
    pairs = {giver: receiver for _, giver, receiver in _pairs(group["id"])}
    names = {p["id"]: p["name"] for p in drawn["participants"]}
    assert after["receiver"]["name"] == names[pairs[_ids(group)["Olga"]]]
    seen = client.post(f"/api/secret-santa/{slug}/me/viewed", headers=headers)
    assert seen.status_code == 200 and seen.json()["viewed"] is True
    organizer = client.get(f"/api/secret-santa/groups/{group['id']}", headers=headers).json()
    assert next(p for p in organizer["participants"] if p["name"] == "Olga")["viewed"] is True
    # The organizer still sees only their own pair, and only through the participant route.
    assert not _keys(organizer) & SECRET_KEYS
    assert mails(kind="santa-drawn") == []


def test_account_access_needs_the_tie(client):
    headers, _ = _auth(client)
    group = _create(client, headers, participants=["Olga", "Bia", "Caio"])
    slug = group["slug"]
    # Not tied yet: the session alone opens nothing.
    assert client.get(f"/api/secret-santa/{slug}/me", headers=headers).status_code == 403
    other, _ = _auth(client, "bia@example.com")
    assert client.get(f"/api/secret-santa/{slug}/me", headers=other).status_code == 403
    broken = client.get(f"/api/secret-santa/{slug}/me", headers={"Authorization": "Bearer nada"})
    assert broken.status_code == 403

    olga = _ids(group)["Olga"]
    client.put(f"/api/secret-santa/groups/{group['id']}/me", json={"participant_id": olga}, headers=headers)
    assert client.get(f"/api/secret-santa/{slug}/me", headers=headers).status_code == 200
    # A token always wins over the session.
    bia = _claim(client, group, "Bia")
    both = client.get(f"/api/secret-santa/{slug}/me", headers={**headers, "X-Participant-Token": bia})
    assert both.json()["me"]["name"] == "Bia" and both.json()["via_account"] is False

    client.post(f"/api/secret-santa/groups/{group['id']}/participants/{olga}/release", headers=headers)
    assert client.get(f"/api/secret-santa/{slug}/me", headers=headers).status_code == 403
