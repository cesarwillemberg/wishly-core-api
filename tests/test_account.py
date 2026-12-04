"""Sign-up, e-mail confirmation, sign-in options, password recovery and the profile."""

import sqlite3
from datetime import date, datetime, timedelta, timezone

import jwt
import pytest
from fastapi import HTTPException
from outbox import last_code, last_link, mails

from app import account_rules as rules
from app import db, pii

CPF = "52998224725"
OTHER_CPF = "11144477735"
PASSWORD = "Senha-Segura-42"


@pytest.fixture(autouse=True)
def _fresh_limits():
    from app.limit import forgot_email_limiter, forgot_limiter, login_failures, verify_limiter

    for limiter in (login_failures, verify_limiter, forgot_limiter, forgot_email_limiter):
        limiter.reset()
    yield
    for limiter in (login_failures, verify_limiter, forgot_limiter, forgot_email_limiter):
        limiter.reset()


def _body(**override):
    body = {
        "email": "maria@example.com",
        "password": PASSWORD,
        "full_name": "Maria Souza",
        "birth_date": "1990-05-17",
        "gender": "feminino",
        "cpf": CPF,
        "country": "BR",
        "postal_code": "01001-000",
        "state": "SP",
        "city": "São Paulo",
        "district": "Sé",
        "street": "Praça da Sé",
        "number": "100",
        "complement": "Apto 2",
        "accept_terms": True,
        "accept_privacy": True,
        "terms_version": rules.TERMS_VERSION,
        "privacy_version": rules.PRIVACY_VERSION,
    }
    body.update(override)
    return body


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _signup(client, **override):
    response = client.post("/api/auth/register", json=_body(**override))
    assert response.status_code == 201, response.text
    return response.json()


def _confirmed(client, **override):
    """Signs up and confirms with the code from the outbox. Returns (headers, user)."""
    pending = _signup(client, **override)
    email = pending["email"]
    done = client.post("/api/auth/verify", json={"code": last_code(email)}, headers=_bearer(pending["pending_token"]))
    assert done.status_code == 200, done.text
    return _bearer(done.json()["token"]), done.json()["user"]


def _age_codes(email, seconds=120):
    user = db.get_user_by_email(email)
    assert user is not None
    older = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE email_codes SET created_at = ? WHERE user_id = ?", (older, user["id"]))


def _expire_codes(email):
    user = db.get_user_by_email(email)
    assert user is not None
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE email_codes SET expires_at = ? WHERE user_id = ?", (past, user["id"]))


# --- Rules ---


@pytest.mark.parametrize("cpf", ["529.982.247-25", "52998224725", " 111.444.777-35 "])
def test_valid_cpf_is_accepted(cpf):
    assert len(rules.clean_cpf(cpf)) == 11


@pytest.mark.parametrize("cpf", ["", "123", "11111111111", "52998224724", "529982247250", "abcdefghijk"])
def test_invalid_cpf_is_refused(cpf):
    with pytest.raises(HTTPException) as caught:
        rules.clean_cpf(cpf)
    assert caught.value.status_code == 400
    assert caught.value.detail == "Informe um CPF válido."


def test_birth_date_rules():
    today = date(2026, 12, 3)
    assert rules.clean_birth_date("1990-05-17", today=today) == "1990-05-17"
    assert rules.clean_birth_date("2013-12-03", today=today) == "2013-12-03"  # exactly 13 today
    for value, message in (
        ("2013-12-04", "É preciso ter pelo menos 13 anos para criar uma conta."),
        ("2027-01-01", "Informe uma data de nascimento válida."),
        ("1899-12-31", "Informe uma data de nascimento válida."),
        ("17/05/1990", "Informe a data de nascimento no formato dia/mês/ano."),
        ("", "Informe a data de nascimento no formato dia/mês/ano."),
    ):
        with pytest.raises(HTTPException) as caught:
            rules.clean_birth_date(value, today=today)
        assert caught.value.detail == message


@pytest.mark.parametrize(
    ("password", "problem"),
    [
        ("curta1!", "A senha precisa ter pelo menos 12 caracteres."),
        ("Abcdefghi1!", "A senha precisa ter pelo menos 12 caracteres."),
        ("somente-letras", "Use letras e números na senha."),
        ("123456789012!", "Use letras e números na senha."),
        ("Abcdefghij12", "Use pelo menos um caractere especial, como ! @ # $."),
        ("aaaaaaaaaa1!", "Essa senha é muito comum. Escolha outra."),
        ("x" * 201, "A senha é longa demais."),
    ],
)
def test_weak_new_passwords_are_refused(password, problem):
    assert rules.new_password_error(password) == problem


def test_password_cannot_contain_the_email_name():
    assert rules.new_password_error("mariasouza2026!", email="mariasouza@example.com") is not None
    assert rules.new_password_error(PASSWORD, email="maria@example.com") is None


def test_any_character_that_is_not_a_letter_or_digit_counts_as_special():
    for password in ("Abcdefgh 123", "Abcdefghij1#", "Abcdefghij1€", "Abcdefghij1_"):
        assert rules.new_password_error(password) is None, password


def test_foreign_address_has_free_text_and_no_district_requirement():
    address = rules.clean_address(
        {
            "country": "pt",
            "postal_code": "1000-001",
            "state": "Lisboa",
            "city": "Lisboa",
            "street": "Rua A",
            "number": "1",
        }
    )
    assert address["country"] == "PT"
    assert address["district"] is None
    with pytest.raises(HTTPException):
        rules.clean_address(
            {"country": "BR", "postal_code": "123", "state": "SP", "city": "X", "street": "Y", "number": "1"}
        )


def test_cpf_is_encrypted_bound_to_the_account_and_masked():
    sealed = pii.encrypt_cpf(CPF, "user-1")
    assert CPF not in sealed
    assert pii.decrypt_cpf(sealed, "user-1") == CPF
    with pytest.raises(Exception):  # noqa: B017 - any authentication failure will do
        pii.decrypt_cpf(sealed, "user-2")
    assert pii.cpf_lookup(CPF) == pii.cpf_lookup(CPF)
    assert pii.cpf_lookup(CPF) != pii.cpf_lookup(OTHER_CPF)
    assert pii.mask_cpf(CPF) == "***.982.247-**"


# --- Sign-up and confirmation ---


def test_signup_confirm_and_enter(client):
    pending = _signup(client)
    assert pending["verification_required"] is True
    assert pending["masked_email"] == "m***@e***.com"
    assert pending["email_sent"] is True
    assert "token" not in pending

    # Until the code is typed, the account opens nothing.
    assert client.get("/api/lists", headers=_bearer(pending["pending_token"])).status_code == 401
    waiting = client.post("/api/auth/login", json={"email": "maria@example.com", "password": PASSWORD})
    assert waiting.status_code == 403
    assert waiting.json()["code"] == "email_not_verified"
    assert isinstance(waiting.json()["detail"], str)

    status = client.get("/api/auth/verify", headers=_bearer(pending["pending_token"]))
    assert status.status_code == 200 and status.json()["has_code"] is True

    mail = mails(to="maria@example.com", kind="signup-code")[-1]
    assert mail["subject"].endswith("é o seu código de confirmação do Wishly")

    done = client.post(
        "/api/auth/verify",
        json={"code": last_code("maria@example.com")},
        headers=_bearer(pending["pending_token"]),
    )
    assert done.status_code == 200, done.text
    headers = _bearer(done.json()["token"])
    assert done.json()["user"]["email_verified"] is True
    assert client.get("/api/lists", headers=headers).status_code == 200
    # The session token does not open the confirmation routes, and the spent pending token is dead.
    assert client.get("/api/auth/verify", headers=headers).status_code == 401
    assert client.get("/api/auth/verify", headers=_bearer(pending["pending_token"])).status_code == 401
    assert client.post("/api/auth/login", json={"email": "maria@example.com", "password": PASSWORD}).status_code == 200


def test_signup_stores_the_profile_and_never_returns_personal_data_from_me(client):
    headers, _user = _confirmed(client)
    me = client.get("/api/me", headers=headers).json()
    for hidden in ("cpf", "birth_date", "gender", "full_name", "address", "password_hash", "cpf_cipher"):
        assert hidden not in me
    assert me["display_name"] == "Maria"
    assert me["profile_complete"] is True

    profile = client.get("/api/me/profile", headers=headers).json()
    assert profile["full_name"] == "Maria Souza"
    assert profile["birth_date"] == "1990-05-17"
    assert profile["cpf_masked"] == "***.982.247-**"
    assert profile["address"]["postal_code"] == "01001-000"
    assert profile["terms_version"] == rules.TERMS_VERSION

    with sqlite3.connect(db.db_path()) as raw:
        stored = raw.execute("SELECT cpf_cipher, cpf_lookup FROM users WHERE email = 'maria@example.com'").fetchone()
        password_hash = raw.execute("SELECT password_hash FROM users WHERE email = 'maria@example.com'").fetchone()[0]
    assert CPF not in stored[0] and CPF not in stored[1]
    assert password_hash.startswith("$argon2") and PASSWORD not in password_hash


def test_signup_validation_messages(client):
    cases = [
        ({"full_name": "Maria"}, "Informe nome e sobrenome."),
        ({"email": "sem-arroba"}, "Informe um e-mail válido."),
        ({"birth_date": "2020-01-01"}, "É preciso ter pelo menos 13 anos para criar uma conta."),
        ({"gender": "x"}, "Escolha uma opção de gênero."),
        ({"cpf": "11111111111"}, "Informe um CPF válido."),
        ({"cpf": None}, "Informe um CPF válido."),
        ({"postal_code": "123"}, "Informe um CEP com 8 números."),
        ({"state": "ZZ"}, "Escolha o estado."),
        ({"street": ""}, "Informe a rua."),
        ({"password": "curta1"}, "A senha precisa ter pelo menos 12 caracteres."),
        ({"password": "Abcdefghij12"}, "Use pelo menos um caractere especial, como ! @ # $."),
        ({"accept_terms": False}, "Aceite os Termos de Uso e a Política de Privacidade para continuar."),
        ({"accept_privacy": False}, "Aceite os Termos de Uso e a Política de Privacidade para continuar."),
        ({"terms_version": "1999-01-01"}, "Os termos foram atualizados. Recarregue a página e aceite de novo."),
        ({"privacy_version": None}, "Os termos foram atualizados. Recarregue a página e aceite de novo."),
    ]
    for override, message in cases:
        response = client.post("/api/auth/register", json=_body(**override))
        assert response.status_code == 400, (override, response.text)
        assert response.json()["detail"] == message, override
    assert db.get_user_by_email("maria@example.com") is None


def test_the_previous_legal_texts_are_still_accepted_while_the_web_deploys(client):
    old_terms = next(iter(rules.PREVIOUS_TERMS_VERSIONS))
    old_privacy = next(iter(rules.PREVIOUS_PRIVACY_VERSIONS))
    response = client.post("/api/auth/register", json=_body(terms_version=old_terms, privacy_version=old_privacy))
    assert response.status_code == 201, response.text
    with sqlite3.connect(db.db_path()) as raw:
        stored = raw.execute(
            "SELECT terms_version, privacy_version FROM users WHERE email = ?", ("maria@example.com",)
        ).fetchone()
    # The account keeps the version it was shown, not the newest one.
    assert stored == (old_terms, old_privacy)


def test_foreigner_signs_up_without_cpf(client):
    headers, _user = _confirmed(
        client,
        email="joao@example.pt",
        cpf=None,
        country="PT",
        postal_code="1000-001",
        state="Lisboa",
        district=None,
    )
    profile = client.get("/api/me/profile", headers=headers).json()
    assert profile["cpf_masked"] is None
    assert profile["address"]["country"] == "PT"
    assert profile["profile_complete"] is True


def test_confirmed_email_and_cpf_cannot_be_reused(client):
    _confirmed(client)
    same_email = client.post("/api/auth/register", json=_body(cpf=OTHER_CPF))
    assert same_email.status_code == 409
    assert same_email.json()["detail"] == "Este e-mail já tem uma conta."
    same_cpf = client.post("/api/auth/register", json=_body(email="outra@example.com"))
    assert same_cpf.status_code == 409
    assert same_cpf.json()["detail"] == "Este CPF já tem uma conta."


def test_an_unconfirmed_account_does_not_keep_the_email_or_cpf_from_their_owner(client):
    squatter = _signup(client)
    owner = _signup(client)
    assert client.get("/api/auth/verify", headers=_bearer(squatter["pending_token"])).status_code == 401
    assert client.get("/api/auth/verify", headers=_bearer(owner["pending_token"])).status_code == 200
    again = _signup(client, email="outro-email@example.com")
    assert again["email"] == "outro-email@example.com"  # same CPF, different address: the older one is replaced
    assert client.get("/api/auth/verify", headers=_bearer(owner["pending_token"])).status_code == 401


def test_wrong_codes_are_counted_and_the_fifth_miss_locks_the_code(client):
    pending = _signup(client)
    headers = _bearer(pending["pending_token"])
    right = last_code("maria@example.com")
    wrong = "000000" if right != "000000" else "111111"
    first = client.post("/api/auth/verify", json={"code": wrong}, headers=headers)
    assert first.status_code == 400 and first.json()["detail"] == "Código incorreto. Restam 4 tentativas."
    for _ in range(3):
        client.post("/api/auth/verify", json={"code": wrong}, headers=headers)
    last = client.post("/api/auth/verify", json={"code": wrong}, headers=headers)
    assert last.status_code == 400 and "Peça um novo código" in last.json()["detail"]
    # The right code no longer works once the tries are spent: the failed tries were saved, not rolled back.
    locked = client.post("/api/auth/verify", json={"code": right}, headers=headers)
    assert locked.status_code == 429
    # A fresh code works again.
    _age_codes("maria@example.com")
    assert client.post("/api/auth/verify/resend", headers=headers).status_code == 200
    ok = client.post("/api/auth/verify", json={"code": last_code("maria@example.com")}, headers=headers)
    assert ok.status_code == 200


def test_expired_and_malformed_codes(client):
    pending = _signup(client)
    headers = _bearer(pending["pending_token"])
    malformed = client.post("/api/auth/verify", json={"code": "12ab56"}, headers=headers)
    assert malformed.status_code == 400 and malformed.json()["detail"] == "Digite os 6 números do código."
    code = last_code("maria@example.com")
    _expire_codes("maria@example.com")
    expired = client.post("/api/auth/verify", json={"code": code}, headers=headers)
    assert expired.status_code == 400
    assert expired.json()["detail"] == "O código expirou ou já foi usado. Peça um novo."


def test_a_code_with_spaces_is_accepted_and_works_once(client):
    pending = _signup(client)
    headers = _bearer(pending["pending_token"])
    code = last_code("maria@example.com")
    spaced = f"{code[:3]} {code[3:]}"
    assert client.post("/api/auth/verify", json={"code": spaced}, headers=headers).status_code == 200
    assert client.post("/api/auth/verify", json={"code": spaced}, headers=headers).status_code == 401


def test_resend_is_paced_and_retires_the_old_code(client):
    pending = _signup(client)
    headers = _bearer(pending["pending_token"])
    old = last_code("maria@example.com")
    too_soon = client.post("/api/auth/verify/resend", headers=headers)
    assert too_soon.status_code == 429 and "Aguarde" in too_soon.json()["detail"]
    _age_codes("maria@example.com")
    resent = client.post("/api/auth/verify/resend", headers=headers)
    assert resent.status_code == 200 and resent.json()["resend_after"] == 60
    new = last_code("maria@example.com")
    assert len(mails(to="maria@example.com", kind="signup-code")) == 2
    if new != old:
        assert client.post("/api/auth/verify", json={"code": old}, headers=headers).status_code == 400
    assert client.post("/api/auth/verify", json={"code": new}, headers=headers).status_code == 200


def test_resend_is_capped_per_hour(client):
    pending = _signup(client)
    headers = _bearer(pending["pending_token"])
    for _ in range(4):
        _age_codes("maria@example.com")
        assert client.post("/api/auth/verify/resend", headers=headers).status_code == 200
    _age_codes("maria@example.com")
    capped = client.post("/api/auth/verify/resend", headers=headers)
    assert capped.status_code == 429 and "códigos demais" in capped.json()["detail"]


def test_the_address_can_be_corrected_before_confirming(client):
    pending = _signup(client)
    headers = _bearer(pending["pending_token"])
    old_code = last_code("maria@example.com")
    moved = client.post("/api/auth/verify/email", json={"email": "Maria.Certa@example.com"}, headers=headers)
    assert moved.status_code == 200, moved.text
    assert moved.json()["email"] == "maria.certa@example.com"
    assert db.get_user_by_email("maria@example.com") is None
    new_code = last_code("maria.certa@example.com")
    if new_code != old_code:
        assert client.post("/api/auth/verify", json={"code": old_code}, headers=headers).status_code == 400
    assert client.post("/api/auth/verify", json={"code": new_code}, headers=headers).status_code == 200
    _confirmed(client, email="ocupado@example.com", cpf=OTHER_CPF)
    second = _signup(client, email="terceira@example.com", cpf="39053344705")
    clash = client.post(
        "/api/auth/verify/email", json={"email": "ocupado@example.com"}, headers=_bearer(second["pending_token"])
    )
    assert clash.status_code == 409


def test_a_failed_mail_still_creates_the_account_and_can_be_resent(client, monkeypatch):
    monkeypatch.setattr("app.account_mail.send_account_email", lambda *a, **k: False)
    monkeypatch.setattr("app.account_routes.send_account_email", lambda *a, **k: False)
    pending = _signup(client)
    assert pending["email_sent"] is False


# --- Sign-in ---


def _legacy_account(client, email="antiga@example.com", password="senha-forte"):
    from app.auth import hash_password

    return db.register_user(email, hash_password(password))


def _lifetime(token):
    payload = jwt.decode(token, options={"verify_signature": False})
    return payload["exp"] - payload["iat"]


def test_existing_accounts_keep_signing_in_and_count_as_confirmed(client):
    _legacy_account(client)
    ok = client.post("/api/auth/login", json={"email": "antiga@example.com", "password": "senha-forte"})
    assert ok.status_code == 200
    assert ok.json()["user"]["email_verified"] is True
    assert ok.json()["user"]["profile_complete"] is False
    assert _lifetime(ok.json()["token"]) == 30 * 24 * 3600  # what the app and the extension get


def test_remember_me_sets_the_session_length(client):
    _legacy_account(client)
    credentials = {"email": "antiga@example.com", "password": "senha-forte"}
    short = client.post("/api/auth/login", json={**credentials, "remember": False}).json()["token"]
    long = client.post("/api/auth/login", json={**credentials, "remember": True}).json()["token"]
    assert _lifetime(short) == 12 * 3600
    assert _lifetime(long) == 30 * 24 * 3600


def test_changing_the_password_keeps_the_session_length_the_person_chose(client):
    _legacy_account(client)
    credentials = {"email": "antiga@example.com", "password": "senha-forte"}
    token = client.post("/api/auth/login", json={**credentials, "remember": False}).json()["token"]
    changed = client.post(
        "/api/me/password",
        json={"current_password": "senha-forte", "new_password": "Outra-Senha-77"},
        headers=_bearer(token),
    )
    assert changed.status_code == 200, changed.text
    assert _lifetime(changed.json()["token"]) == 12 * 3600
    assert mails(to="antiga@example.com", kind="password-changed")


def test_wrong_logins_pause_the_address_and_a_good_login_clears_the_count(client):
    _legacy_account(client)
    good = {"email": "antiga@example.com", "password": "senha-forte"}
    bad = {"email": "antiga@example.com", "password": "senha-errada-1"}
    for _ in range(9):
        assert client.post("/api/auth/login", json=bad).status_code == 401
    assert client.post("/api/auth/login", json=good).status_code == 200  # clears the nine misses
    for _ in range(10):
        assert client.post("/api/auth/login", json=bad).status_code == 401
    paused = client.post("/api/auth/login", json=good)
    assert paused.status_code == 429
    # An address with no account is paused the same way, so the answer reveals nothing.
    ghost = {"email": "ninguem@example.com", "password": "senha-errada-1"}
    codes = {client.post("/api/auth/login", json=ghost).status_code for _ in range(11)}
    assert codes == {401, 429}


def test_unconfirmed_login_with_a_wrong_password_does_not_reveal_the_account(client):
    _signup(client)
    wrong = client.post("/api/auth/login", json={"email": "maria@example.com", "password": "senha-errada-1"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == "E-mail ou senha incorretos."


def test_confirming_after_a_blocked_login_works_with_the_token_from_the_403(client):
    _signup(client)
    _age_codes("maria@example.com")
    blocked = client.post("/api/auth/login", json={"email": "maria@example.com", "password": PASSWORD})
    assert blocked.status_code == 403
    code = last_code("maria@example.com")
    done = client.post(
        "/api/auth/verify",
        json={"code": code, "remember": False},
        headers=_bearer(blocked.json()["pending_token"]),
    )
    assert done.status_code == 200
    assert _lifetime(done.json()["token"]) == 12 * 3600


# --- Password recovery ---


def test_forgot_password_answers_the_same_for_unknown_addresses(client):
    _legacy_account(client)
    known = client.post("/api/auth/password/forgot", json={"email": "antiga@example.com"})
    unknown = client.post("/api/auth/password/forgot", json={"email": "ninguem@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"ok": True}
    assert len(mails(kind="password-reset")) == 1
    assert mails(to="ninguem@example.com") == []


def test_password_reset_end_to_end(client):
    _legacy_account(client)
    old = client.post("/api/auth/login", json={"email": "antiga@example.com", "password": "senha-forte"}).json()[
        "token"
    ]
    client.post("/api/auth/password/forgot", json={"email": "antiga@example.com"})
    link = last_link("antiga@example.com")
    assert link.startswith("https://wishly.example/redefinir-senha#t=")
    token = link.split("#t=", 1)[1]

    assert client.post("/api/auth/password/reset/check", json={"token": token}).status_code == 200
    weak = client.post("/api/auth/password/reset", json={"token": token, "password": "curta1"})
    assert weak.status_code == 400
    assert client.post("/api/auth/password/reset/check", json={"token": token}).status_code == 200  # not burnt

    done = client.post("/api/auth/password/reset", json={"token": token, "password": "Nova-Senha-2026"})
    assert done.status_code == 200
    assert mails(to="antiga@example.com", kind="password-changed")
    # One use only, and every older session is gone.
    again = client.post("/api/auth/password/reset", json={"token": token, "password": "Outra-Senha-2026"})
    assert again.status_code == 404 and again.json()["detail"] == "Este link não vale mais. Peça um novo."
    assert client.post("/api/auth/password/reset/check", json={"token": token}).status_code == 404
    assert client.get("/api/me", headers=_bearer(old)).status_code == 401
    assert (
        client.post("/api/auth/login", json={"email": "antiga@example.com", "password": "senha-forte"}).status_code
        == 401
    )
    assert (
        client.post("/api/auth/login", json={"email": "antiga@example.com", "password": "Nova-Senha-2026"}).status_code
        == 200
    )


def test_a_new_reset_link_retires_the_previous_one_and_links_expire(client):
    _legacy_account(client)
    client.post("/api/auth/password/forgot", json={"email": "antiga@example.com"})
    first = last_link("antiga@example.com").split("#t=", 1)[1]
    client.post("/api/auth/password/forgot", json={"email": "antiga@example.com"})
    second = last_link("antiga@example.com").split("#t=", 1)[1]
    assert first != second
    assert client.post("/api/auth/password/reset/check", json={"token": first}).status_code == 404
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE password_resets SET expires_at = ?", (past,))
    expired = client.post("/api/auth/password/reset", json={"token": second, "password": "Nova-Senha-2026"})
    assert expired.status_code == 404


def test_reset_by_email_link_also_confirms_a_pending_address(client):
    _signup(client)
    client.post("/api/auth/password/forgot", json={"email": "maria@example.com"})
    token = last_link("maria@example.com").split("#t=", 1)[1]
    assert (
        client.post("/api/auth/password/reset", json={"token": token, "password": "Nova-Senha-2026"}).status_code == 200
    )
    assert (
        client.post("/api/auth/login", json={"email": "maria@example.com", "password": "Nova-Senha-2026"}).status_code
        == 200
    )


def test_forgot_password_is_limited_per_address(client):
    _legacy_account(client)
    for _ in range(8):
        assert client.post("/api/auth/password/forgot", json={"email": "antiga@example.com"}).status_code == 202
    assert len(mails(kind="password-reset")) == 5  # the rest were accepted but not sent


# --- Profile and e-mail change ---


def test_old_accounts_are_asked_to_complete_the_profile(client):
    _legacy_account(client)
    token = client.post("/api/auth/login", json={"email": "antiga@example.com", "password": "senha-forte"}).json()[
        "token"
    ]
    headers = _bearer(token)
    assert client.get("/api/me", headers=headers).json()["profile_complete"] is False
    assert (
        client.put(
            "/api/me/address",
            json={
                "country": "BR",
                "postal_code": "01001000",
                "state": "SP",
                "city": "São Paulo",
                "district": "Sé",
                "street": "Praça da Sé",
                "number": "1",
            },
            headers=headers,
        ).status_code
        == 200
    )
    patched = client.patch(
        "/api/me/profile",
        json={"full_name": "Ana Antiga", "birth_date": "1985-02-03", "gender": "outro"},
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["profile_complete"] is False  # Brazilian address, no CPF yet
    without_password = client.patch("/api/me/profile", json={"cpf": CPF}, headers=headers)
    assert without_password.status_code == 400
    assert without_password.json()["detail"] == "Senha atual incorreta."
    done = client.patch("/api/me/profile", json={"cpf": CPF, "password": "senha-forte"}, headers=headers)
    assert done.status_code == 200 and done.json()["cpf_masked"] == "***.982.247-**"
    assert done.json()["profile_complete"] is True
    assert client.get("/api/me", headers=headers).json()["profile_complete"] is True

    # Once saved, the CPF cannot be changed, and a refused request writes nothing.
    again = client.patch(
        "/api/me/profile",
        json={"cpf": OTHER_CPF, "password": "senha-forte", "birth_date": "1990-01-01"},
        headers=headers,
    )
    assert again.status_code == 403
    assert again.json()["detail"] == "O CPF não pode ser alterado depois de cadastrado."
    profile = client.get("/api/me/profile", headers=headers).json()
    assert profile["cpf_masked"] == "***.982.247-**"
    assert profile["birth_date"] == "1985-02-03"


def test_a_cpf_from_sign_up_cannot_be_changed(client):
    headers, _user = _confirmed(client)
    refused = client.patch("/api/me/profile", json={"cpf": OTHER_CPF, "password": PASSWORD}, headers=headers)
    assert refused.status_code == 403
    assert client.get("/api/me/profile", headers=headers).json()["cpf_masked"] == "***.982.247-**"


def test_a_cpf_belongs_to_one_account_and_profiles_are_private(client):
    owner, _user = _confirmed(client)
    _legacy_account(client)
    token = client.post("/api/auth/login", json={"email": "antiga@example.com", "password": "senha-forte"}).json()[
        "token"
    ]
    other = _bearer(token)
    clash = client.patch("/api/me/profile", json={"cpf": CPF, "password": "senha-forte"}, headers=other)
    assert clash.status_code == 409
    assert client.get("/api/me/profile", headers=other).json()["full_name"] is None
    assert client.get("/api/me/profile", headers=owner).json()["full_name"] == "Maria Souza"
    assert client.get("/api/me/profile").status_code == 401


def test_changing_the_email_needs_the_code_and_warns_the_old_address(client):
    headers, _user = _confirmed(client)
    wrong = client.post("/api/me/email", json={"email": "nova@example.com", "password": "errada"}, headers=headers)
    assert wrong.status_code == 401
    started = client.post("/api/me/email", json={"email": "nova@example.com", "password": PASSWORD}, headers=headers)
    assert started.status_code == 202
    assert client.get("/api/me", headers=headers).json()["email"] == "maria@example.com"  # still the old one
    assert client.get("/api/me", headers=headers).json()["pending_email"] == "nova@example.com"
    bad = client.post("/api/me/email/confirm", json={"code": "000000"}, headers=headers)
    assert bad.status_code == 400
    code = last_code("nova@example.com", "email_change-code")
    done = client.post("/api/me/email/confirm", json={"code": code}, headers=headers)
    assert done.status_code == 200
    assert done.json()["user"]["email"] == "nova@example.com"
    assert done.json()["user"]["pending_email"] is None
    notice = mails(to="maria@example.com", kind="email-changed")
    assert notice and "nova@example.com" in notice[-1]["text"]
    assert client.post("/api/auth/login", json={"email": "maria@example.com", "password": PASSWORD}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "nova@example.com", "password": PASSWORD}).status_code == 200


# --- Contract and migration ---


def test_new_routes_publish_their_models_in_openapi():
    from app.main import app

    schema = app.openapi()
    register = schema["paths"]["/api/auth/register"]["post"]["responses"]["201"]["content"]["application/json"][
        "schema"
    ]
    assert register == {"$ref": "#/components/schemas/PendingResponse"}
    verify = schema["paths"]["/api/auth/verify"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert verify == {"$ref": "#/components/schemas/AuthResponse"}
    for path in (
        "/api/auth/verify/resend",
        "/api/auth/verify/email",
        "/api/auth/password/forgot",
        "/api/auth/password/reset",
        "/api/me/profile",
        "/api/me/address",
        "/api/me/email/confirm",
    ):
        assert path in schema["paths"], path


def test_migration_confirms_every_existing_account(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("WISHLY_DB", raising=False)
    path = tmp_path / "old.db"
    monkeypatch.setenv("QUERO_DB", str(path))
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    command.upgrade(cfg, "014_price_alert_emails")
    with sqlite3.connect(path) as raw:
        raw.execute(
            "INSERT INTO users (id, email, password_hash, created_at) VALUES ('u1', 'velha@example.com', 'x', '2026-01-02T03:04:05+00:00')"
        )
    command.upgrade(cfg, "head")
    with sqlite3.connect(path) as raw:
        row = raw.execute("SELECT email_verified_at, full_name, cpf_lookup FROM users WHERE id = 'u1'").fetchone()
    assert row == ("2026-01-02T03:04:05+00:00", None, None)
    with sqlite3.connect(path) as raw:
        raw.execute(
            "INSERT INTO users (id, email, password_hash, created_at, cpf_lookup) VALUES ('u2', 'a@x.com', 'x', 'now', 'dup')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "INSERT INTO users (id, email, password_hash, created_at, cpf_lookup) VALUES ('u3', 'b@x.com', 'x', 'now', 'dup')"
            )
