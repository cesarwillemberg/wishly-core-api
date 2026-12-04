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
    _db_execute("UPDATE santa_groups SET delete_after = ? WHERE id = ?", (past, group["id"]))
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
    assert set(person) == {"id", "name", "claimed", "viewed", "has_wishlist"}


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
