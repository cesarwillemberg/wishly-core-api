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


# --- Tying a participant to their account ---


def _person(group, name):
    return next(p for p in group["participants"] if p["name"] == name)


def _token_headers(token):
    return {"X-Participant-Token": token}


def test_claiming_with_a_session_ties_the_name_to_the_account(client):
    owner, _ = _auth(client)
    guest, _ = _auth(client, "bia@example.com")
    group = _create(client, owner)
    slug = group["slug"]

    claimed = client.post(
        f"/api/secret-santa/{slug}/claim", json={"participant_id": _person(group, "Bia")["id"]}, headers=guest
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json() == {"token": None, "participant_id": _person(group, "Bia")["id"]}
    me = client.get(f"/api/secret-santa/{slug}/me", headers=guest).json()
    assert me["me"]["name"] == "Bia" and me["via_account"] is True
    [event] = _events(client, guest)
    assert (event["role"], event["public_id"]) == ("participant", slug)

    # One person per account in each group.
    second = client.post(
        f"/api/secret-santa/{slug}/claim", json={"participant_id": _person(group, "Caio")["id"]}, headers=guest
    )
    assert second.status_code == 409
    joined = client.post(f"/api/secret-santa/{slug}/join", json={"name": "Zé"}, headers=guest)
    assert joined.status_code == 409

    # The organizer never learns that this person has an account.
    panel = client.get(f"/api/secret-santa/groups/{group['id']}", headers=owner).json()
    assert _person(panel, "Bia")["claimed"] is True and _person(panel, "Bia")["is_me"] is False

    # Releasing the name unties the account.
    release = f"/api/secret-santa/groups/{group['id']}/participants/{_person(group, 'Bia')['id']}/release"
    assert client.post(release, headers=owner).status_code == 200
    assert _events(client, guest) == []


def test_joining_with_a_session_and_without_one(client):
    owner, _ = _auth(client)
    guest, _ = _auth(client, "zeca@example.com")
    group = _create(client, owner)
    slug = group["slug"]
    joined = client.post(f"/api/secret-santa/{slug}/join", json={"name": "Zeca"}, headers=guest)
    assert joined.status_code == 201, joined.text
    assert joined.json()["token"] is None
    assert [event["detail"] for event in _events(client, guest)] == ["Você é Zeca"]

    anonymous = client.post(f"/api/secret-santa/{slug}/join", json={"name": "Lia"})
    assert anonymous.status_code == 201
    token = anonymous.json()["token"]
    assert isinstance(token, str) and token
    assert client.get(f"/api/secret-santa/{slug}/me", headers=_token_headers(token)).json()["via_account"] is False


def test_saving_a_name_picked_before_on_the_account(client):
    owner, _ = _auth(client)
    guest, _ = _auth(client, "bia@example.com")
    group = _create(client, owner)
    slug = group["slug"]
    token = client.post(f"/api/secret-santa/{slug}/claim", json={"participant_id": _person(group, "Bia")["id"]}).json()[
        "token"
    ]
    url = f"/api/secret-santa/{slug}/me/account"

    assert client.post(url, json={"participant_token": token}).status_code == 401
    assert client.post(url, json={"participant_token": "errado"}, headers=guest).status_code == 403
    tied = client.post(url, json={"participant_token": token}, headers=guest)
    assert tied.status_code == 200, tied.text
    assert tied.json()["via_account"] is True and tied.json()["me"]["name"] == "Bia"
    # The personal token stops working; the session opens the part.
    assert client.get(f"/api/secret-santa/{slug}/me", headers=_token_headers(token)).status_code == 403
    assert client.get(f"/api/secret-santa/{slug}/me", headers=guest).status_code == 200
    assert [event["role"] for event in _events(client, guest)] == ["participant"]

    # Another name of the same group cannot go to the same account.
    other = client.post(
        f"/api/secret-santa/{slug}/claim", json={"participant_id": _person(group, "Caio")["id"]}
    ).json()["token"]
    assert client.post(url, json={"participant_token": other}, headers=guest).status_code == 409


def test_removing_from_the_account_keeps_the_part_with_a_new_token(client):
    owner, owner_user = _auth(client)
    guest, guest_user = _auth(client, "bia@example.com")
    group = _create(client, owner)
    slug = group["slug"]
    url = f"/api/secret-santa/{slug}/me/account"
    assert client.delete(url).status_code == 401
    assert client.delete(url, headers=guest).status_code == 404

    client.post(f"/api/secret-santa/{slug}/claim", json={"participant_id": _person(group, "Bia")["id"]}, headers=guest)
    client.post(f"/api/secret-santa/{slug}/me/wishes", json={"title": "Livro"}, headers=guest)
    [own_list] = [item for item in client.get("/api/lists", headers=guest).json()["lists"]]
    linked = client.put(f"/api/secret-santa/{slug}/me/list", json={"list_id": own_list["id"]}, headers=guest)
    assert linked.status_code == 200, linked.text
    drawn = client.post(f"/api/secret-santa/groups/{group['id']}/draw", json={"expected_version": 0}, headers=owner)
    assert drawn.status_code == 200
    receiver = client.get(f"/api/secret-santa/{slug}/me", headers=guest).json()["receiver"]["name"]

    untied = client.delete(url, headers=guest)
    assert untied.status_code == 200, untied.text
    token = untied.json()["token"]
    assert untied.json()["participant_id"] == _person(group, "Bia")["id"]
    me = client.get(f"/api/secret-santa/{slug}/me", headers=_token_headers(token)).json()
    assert me["via_account"] is False
    assert me["receiver"]["name"] == receiver
    assert [wish["title"] for wish in me["me"]["wishes"]] == ["Livro"]
    assert me["me"]["list_id"] is None
    assert client.get(f"/api/secret-santa/{slug}/me", headers=guest).status_code == 403
    assert _events(client, guest) == []

    # And back again.
    assert client.post(url, json={"participant_token": token}, headers=guest).status_code == 200
    assert [event["role"] for event in _events(client, guest)] == ["participant"]

    # The organizer unties through "Não sou eu" instead.
    client.put(
        f"/api/secret-santa/groups/{group['id']}/me",
        json={"participant_id": _person(group, "Ana")["id"]},
        headers=owner,
    )
    assert client.get(f"/api/secret-santa/{slug}/me", headers=owner).json()["organizer"] is True
    assert client.get(f"/api/secret-santa/{slug}/me", headers=guest).json()["organizer"] is False
    assert client.delete(url, headers=owner).status_code == 409
    assert owner_user["id"] != guest_user["id"]
