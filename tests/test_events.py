from datetime import datetime, timedelta, timezone

SECRET_KEYS = {"token", "token_hash", "email", "receiver", "pairs", "assignments", "joined", "total"}


def _auth(client, email="ana@example.com", password="senha-forte"):
    from app import db
    from app.auth import hash_password

    db.register_user(email.strip().lower(), hash_password(password))
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


def _create(client, headers, **overrides):
    body = {"name": "Família", "participants": ["Ana", "Bia", "Caio", "Duda", "Edu"], "exclusions": []}
    body.update(overrides)
    response = client.post("/api/secret-santa/groups", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _sql(sql, params=()):
    from app import db

    with db.connect() as conn:
        conn.execute(sql, params)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _events(client, headers):
    response = client.get("/api/me/events", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["events"]


def _tie(group, name, user_id):
    person = next(p for p in group["participants"] if p["name"] == name)
    _sql(
        "UPDATE santa_participants SET user_id = ?, claimed_at = ? WHERE id = ?",
        (user_id, _iso(datetime.now(timezone.utc)), person["id"]),
    )


def test_needs_a_session(client):
    assert client.get("/api/me/events").status_code == 401


def test_the_organizer_sees_their_group_with_how_many_joined(client):
    headers, _ = _auth(client)
    group = _create(client, headers)
    [event] = _events(client, headers)
    assert event == {
        "id": group["id"],
        "kind": "secret_santa",
        "kind_label": "Amigo secreto",
        "category": None,
        "custom_label": None,
        "title": "Família",
        "starts_at": None,
        "created_at": group["created_at"],
        "role": "organizer",
        "status": "draft",
        "status_label": "Aguardando o sorteio",
        "detail": "0 de 5 já entraram",
        "attention": False,
        "public_id": None,
    }


def test_an_organizer_taking_part_shows_once_as_organizer(client):
    headers, _ = _auth(client)
    _create(client, headers, organizer_index=0)
    [event] = _events(client, headers)
    assert event["role"] == "organizer"
    assert event["detail"] == "1 de 5 já entraram"


def test_a_participant_sees_only_their_own_state(client):
    owner, _ = _auth(client)
    guest, guest_user = _auth(client, "bia@example.com")
    group = _create(client, owner)
    assert _events(client, guest) == []
    _tie(group, "Bia", guest_user["id"])

    [event] = _events(client, guest)
    assert event["role"] == "participant"
    assert event["public_id"] == group["slug"]
    assert event["detail"] == "Você é Bia"
    assert (event["status"], event["status_label"], event["attention"]) == ("draft", "Aguardando o sorteio", False)
    assert not SECRET_KEYS & set(event)

    drawn = client.post(f"/api/secret-santa/groups/{group['id']}/draw", json={"expected_version": 0}, headers=owner)
    assert drawn.status_code == 200, drawn.text
    [event] = _events(client, guest)
    assert (event["status"], event["status_label"], event["attention"]) == (
        "drawn",
        "Sorteio feito: veja quem você tirou",
        True,
    )
    assert client.post(f"/api/secret-santa/{group['slug']}/me/viewed", headers=guest).status_code == 200
    [event] = _events(client, guest)
    assert (event["status_label"], event["attention"]) == ("Sorteio feito", False)

    # The organizer's own card after the draw.
    [mine] = _events(client, owner)
    assert (mine["status_label"], mine["detail"], mine["public_id"]) == ("Sorteio feito", None, None)


def test_expired_and_foreign_events_never_show(client):
    owner, _ = _auth(client)
    other, _ = _auth(client, "caio@example.com")
    group = _create(client, owner)
    _create(client, other, name="Firma")
    assert [event["title"] for event in _events(client, owner)] == ["Família"]
    past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
    _sql("UPDATE events SET delete_after = ? WHERE id = ?", (past, group["id"]))
    assert _events(client, owner) == []


def test_an_unknown_kind_is_left_out(client):
    owner, user = _auth(client)
    now = _iso(datetime.now(timezone.utc))
    later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _sql(
        """
        INSERT INTO events (id, kind, owner_id, title, delete_after, created_at, updated_at)
        VALUES ('e1', 'vaquinha', ?, 'Churrasco', ?, ?, ?)
        """,
        (user["id"], later, now, now),
    )
    assert _events(client, owner) == []


def test_upcoming_first_then_without_date_then_past(client, monkeypatch):
    from app import plans

    monkeypatch.setattr(plans, "limits_for", lambda user: plans.UNLIMITED)
    owner, _ = _auth(client)
    now = datetime.now(timezone.utc)
    far = _create(client, owner, name="Longe", event_at=_iso(now + timedelta(days=40)))
    soon = _create(client, owner, name="Logo", event_at=_iso(now + timedelta(days=3)))
    _create(client, owner, name="Sem data")
    gone = _create(client, owner, name="Passou")
    _sql("UPDATE events SET starts_at = ? WHERE id = ?", (_iso(now - timedelta(days=2)), gone["id"]))
    assert [event["title"] for event in _events(client, owner)] == ["Logo", "Longe", "Sem data", "Passou"]
    assert soon["id"] != far["id"]
