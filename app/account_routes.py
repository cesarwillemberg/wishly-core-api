"""Sign-up, e-mail confirmation, password recovery, profile and e-mail change.

These routes publish their request and response models in OpenAPI (`response_model=`), unlike the
older routes in `main.py`. They depend only on `auth`, `db`, `limit` and the account modules, never
on `main.py`, so `main.py` can import the helpers it shares (`public_user`, `auth_payload`).

Anything that has to survive an error answer (a wrong code that counts as a try) calls
`db.commit_request()` first, because the request connection rolls back on a 4xx.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app import account_rules as rules
from app import db, pii, plans
from app.account_codes import (
    CODE_MAX_ATTEMPTS,
    RESEND_SECONDS,
    RESENDS_PER_HOUR,
    clean_code,
    code_digest,
    code_expiry,
    code_matches,
    hour_ago,
    new_code,
    new_reset_token,
    reset_expiry,
    seconds_until_resend,
    token_digest,
)
from app.account_mail import (
    email_change_code_email,
    email_changed_notice_email,
    password_changed_email,
    password_reset_email,
    send_account_email,
    signup_code_email,
)
from app.auth import (
    current_user,
    hash_password,
    issue_pending_token,
    issue_token,
    password_needs_rehash,
    pending_user,
    remembered,
    verify_password,
)
from app.limit import (
    forgot_email_limiter,
    limit_account,
    limit_auth,
    limit_forgot,
    limit_verify,
    login_failures,
)
from app.rows import StoredUser, User

JsonObject = dict[str, Any]
router = APIRouter()

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Brazil has no daylight saving time since 2019, so Brasília time is a fixed UTC-3.
_BRASILIA = timezone(timedelta(hours=-3))
_SIGNUP_ONLY_ON_SITE = "Para criar uma conta, use o site do Wishly."
_NOT_VERIFIED = "Confirme seu e-mail para entrar. Abra o site para receber um novo código."


def web_base() -> str:
    return (os.environ.get("PUBLIC_WEB_BASE") or "https://cesarwillemberg.github.io/wishly-mobile").rstrip("/")


def clean_email(value: str | None) -> str:
    email = (value or "").strip().lower()
    if not _EMAIL.match(email) or len(email) > 200:
        raise HTTPException(400, "Informe um e-mail válido.")
    return email


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    name, _, tld = domain.rpartition(".")
    return f"{local[:1]}***@{name[:1]}***.{tld}"


# --- Models ---


class PublicUser(BaseModel):
    id: str
    email: str
    created_at: str
    email_price_alerts: bool
    display_name: str | None
    has_avatar: bool
    avatar_at: str | None
    email_verified: bool
    profile_complete: bool
    pending_email: str | None
    plan: Literal["free", "plus"] = "free"


class AuthResponse(BaseModel):
    token: str
    user: PublicUser


class PendingResponse(BaseModel):
    """An account that still has to confirm its e-mail. `pending_token` opens only the confirmation routes."""

    verification_required: Literal[True] = True
    pending_token: str
    email: str
    masked_email: str
    resend_after: int
    email_sent: bool


class VerifyStatus(BaseModel):
    email: str
    masked_email: str
    resend_after: int
    has_code: bool
    email_sent: bool = True


class EmailChangeStarted(BaseModel):
    pending_email: str
    masked_email: str
    resend_after: int
    email_sent: bool


class Ack(BaseModel):
    ok: bool = True


class RegisterBody(BaseModel):
    """Every field is optional here so an old client (e-mail and password only) gets a pt-BR 400, not a 422."""

    model_config = ConfigDict(extra="ignore")
    email: str | None = None
    password: str | None = None
    full_name: str | None = None
    birth_date: str | None = None
    gender: str | None = None
    cpf: str | None = None
    country: str | None = None
    postal_code: str | None = None
    state: str | None = None
    city: str | None = None
    district: str | None = None
    street: str | None = None
    number: str | None = None
    complement: str | None = None
    accept_terms: bool = False
    accept_privacy: bool = False
    terms_version: str | None = None
    privacy_version: str | None = None


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    email: str
    password: str
    remember: bool = True


class CodeBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    code: str | None = None
    remember: bool = True


class EmailBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    email: str | None = None


class ResetCheckBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    token: str | None = None


class ResetBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    token: str | None = None
    password: str | None = None


class EmailChangeBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    email: str | None = None
    password: str | None = None


class AddressModel(BaseModel):
    country: str
    postal_code: str | None
    state: str | None
    city: str
    district: str | None
    street: str
    number: str
    complement: str | None


class ProfileResponse(BaseModel):
    email: str
    email_verified: bool
    pending_email: str | None
    display_name: str | None
    full_name: str | None
    birth_date: str | None
    gender: str | None
    cpf_masked: str | None
    address: AddressModel | None
    profile_complete: bool
    terms_version: str | None
    privacy_version: str | None


class ProfileUpdate(BaseModel):
    """Only the fields sent change. The CPF can be set once, with the current password; never changed after."""

    model_config = ConfigDict(extra="ignore")
    full_name: str | None = None
    birth_date: str | None = None
    gender: str | None = None
    cpf: str | None = None
    password: str | None = None


class AddressBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    country: str | None = None
    postal_code: str | None = None
    state: str | None = None
    city: str | None = None
    district: str | None = None
    street: str | None = None
    number: str | None = None
    complement: str | None = None


# --- Shared helpers ---


def public_user(user: User) -> JsonObject:
    return {
        "id": user["id"],
        "email": user["email"],
        "created_at": user["created_at"],
        "email_price_alerts": user["email_price_alerts"],
        "display_name": user["display_name"],
        "has_avatar": user["has_avatar"],
        "avatar_at": user["avatar_at"],
        "email_verified": user["email_verified"],
        "profile_complete": user["profile_complete"],
        "pending_email": db.pending_email_change(user["id"]) if user["email_verified"] else None,
        "plan": plans.plan_of(user),
    }


def auth_payload(user: User, *, remember: bool = True) -> JsonObject:
    return {
        "token": issue_token(user["id"], user["email"], user["token_version"], remember=remember),
        "user": public_user(user),
    }


def _greeting_name(user: User) -> str | None:
    if user["display_name"]:
        return user["display_name"]
    return rules.first_name(user["full_name"]) if user["full_name"] else None


def _require_password(user: User, password: str | None, *, status: int = 401) -> StoredUser:
    """The stored account once `password` matches. A form that is not a sign-in asks for `status=400`, because
    the web treats any 401 as an expired session and would send the person away."""
    found = db.get_user_by_email(user["email"])
    if found is None or not verify_password(password or "", found["password_hash"]):
        raise HTTPException(status, "Senha atual incorreta.")
    return found


def _send_code(
    user: User,
    purpose: Literal["signup", "email_change"],
    email: str,
    *,
    strict: bool,
    respect_wait: bool = True,
) -> tuple[bool, int]:
    """Makes and mails a new code. Returns (mail accepted, seconds until another may be asked).

    `strict` answers 429 when the pacing rules forbid a code; otherwise it just reports that none was sent.
    `respect_wait=False` skips the 60-second pause, for a code that goes to a new address (the hourly cap stays).
    """
    newest, recent = db.email_code_activity(user["id"], purpose, hour_ago())
    wait = seconds_until_resend(newest)
    if respect_wait and wait > 0:
        if strict:
            raise HTTPException(429, f"Aguarde {wait} segundos para pedir outro código.")
        return False, wait
    if recent >= RESENDS_PER_HOUR:
        if strict:
            raise HTTPException(429, "Você pediu códigos demais. Tente de novo em uma hora.")
        return False, 3600
    code = new_code()
    code_id = str(uuid4())
    db.create_email_code(code_id, user["id"], purpose, email, code_digest(code_id, code), code_expiry())
    # The code row (and a new account) must be saved before a slow mail call, and survive a later error.
    db.commit_request()
    build = signup_code_email if purpose == "signup" else email_change_code_email
    message = build(code, name=_greeting_name(user), web=web_base())
    sent = send_account_email(
        email, message, kind=f"{purpose}-code", user_id=user["id"], idempotency_key=f"account-code/{code_id}"
    )
    return sent, RESEND_SECONDS


def _check_code(user: User, purpose: Literal["signup", "email_change"], raw: str | None) -> str:
    """Spends the current code if `raw` is right. Returns the address the code was sent to."""
    code = clean_code(raw)
    if code is None:
        raise HTTPException(400, "Digite os 6 números do código.")
    active = db.get_active_email_code(user["id"], purpose)
    if active is None:
        raise HTTPException(400, "O código expirou ou já foi usado. Peça um novo.")
    counted = db.bump_code_attempt(active["id"], CODE_MAX_ATTEMPTS)
    db.commit_request()
    if not counted:
        raise HTTPException(429, "Você errou o código muitas vezes. Peça um novo código.")
    if not code_matches(active["id"], code, active["code_digest"]):
        left = CODE_MAX_ATTEMPTS - (active["attempts"] + 1)
        if left <= 0:
            raise HTTPException(400, "Código incorreto. Peça um novo código.")
        if left == 1:
            raise HTTPException(400, "Código incorreto. Resta 1 tentativa.")
        raise HTTPException(400, f"Código incorreto. Restam {left} tentativas.")
    if not db.consume_email_code(active["id"]):
        raise HTTPException(400, "O código expirou ou já foi usado. Peça um novo.")
    return active["email"]


def _pending_response(user: User, *, email_sent: bool, resend_after: int) -> JsonObject:
    return {
        "verification_required": True,
        "pending_token": issue_pending_token(user["id"], user["token_version"]),
        "email": user["email"],
        "masked_email": mask_email(user["email"]),
        "resend_after": resend_after,
        "email_sent": email_sent,
    }


def notify_password_changed(user: User) -> None:
    """Best effort: a failed mail never blocks the change itself."""
    when = datetime.now(timezone.utc).astimezone(_BRASILIA).strftime("%d/%m/%Y às %H:%M")
    message = password_changed_email(name=_greeting_name(user), web=web_base(), when=when)
    send_account_email(
        user["email"],
        message,
        kind="password-changed",
        user_id=user["id"],
        idempotency_key=f"account-password-changed/{user['id']}/{user['token_version']}",
    )


# --- Sign-up and confirmation ---


@router.post("/api/auth/register", status_code=201, response_model=PendingResponse)
def register(body: RegisterBody, _: None = Depends(limit_auth)) -> JsonObject:
    if body.full_name is None and body.birth_date is None and body.gender is None and body.country is None:
        # The old form (and any client that was not updated) sends only e-mail and password.
        raise HTTPException(400, _SIGNUP_ONLY_ON_SITE)
    email = clean_email(body.email)
    full_name = rules.clean_full_name(body.full_name)
    birth_date = rules.clean_birth_date(body.birth_date)
    gender = rules.clean_gender(body.gender)
    address = rules.clean_address(
        {
            "country": body.country,
            "postal_code": body.postal_code,
            "state": body.state,
            "city": body.city,
            "district": body.district,
            "street": body.street,
            "number": body.number,
            "complement": body.complement,
        }
    )
    cpf = rules.clean_cpf(body.cpf) if address["country"] == "BR" else None
    password = rules.clean_new_password(body.password, email=email)
    if not (body.accept_terms and body.accept_privacy):
        raise HTTPException(400, "Aceite os Termos de Uso e a Política de Privacidade para continuar.")
    versions = rules.accepted_versions(body.terms_version, body.privacy_version)
    if versions is None:
        raise HTTPException(400, "Os termos foram atualizados. Recarregue a página e aceite de novo.")
    terms_version, privacy_version = versions
    try:
        user = db.register_user(
            email,
            hash_password(password),
            profile={
                "display_name": rules.first_name(full_name),
                "full_name": full_name,
                "birth_date": birth_date,
                "gender": gender,
                "terms_version": terms_version,
                "privacy_version": privacy_version,
            },
            address=address,
            cpf_cipher=(lambda user_id: pii.encrypt_cpf(cpf, user_id)) if cpf else None,
            cpf_lookup=pii.cpf_lookup(cpf) if cpf else None,
            verified=False,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    sent, wait = _send_code(user, "signup", user["email"], strict=False)
    return _pending_response(user, email_sent=sent, resend_after=wait)


@router.get("/api/auth/verify", response_model=VerifyStatus)
def verify_status(user: User = Depends(pending_user)) -> JsonObject:
    newest, _count = db.email_code_activity(user["id"], "signup", hour_ago())
    return {
        "email": user["email"],
        "masked_email": mask_email(user["email"]),
        "resend_after": seconds_until_resend(newest),
        "has_code": db.get_active_email_code(user["id"], "signup") is not None,
    }


@router.post("/api/auth/verify", response_model=AuthResponse)
def verify(body: CodeBody, user: User = Depends(pending_user), _: None = Depends(limit_verify)) -> JsonObject:
    _check_code(user, "signup", body.code)
    confirmed = db.mark_email_verified(user["id"])
    if confirmed is None:
        raise HTTPException(404, "Conta não encontrada.")
    return auth_payload(confirmed, remember=body.remember)


@router.post("/api/auth/verify/resend", response_model=VerifyStatus)
def verify_resend(user: User = Depends(pending_user), _: None = Depends(limit_verify)) -> JsonObject:
    sent, wait = _send_code(user, "signup", user["email"], strict=True)
    return {
        "email": user["email"],
        "masked_email": mask_email(user["email"]),
        "resend_after": wait,
        "has_code": True,
        "email_sent": sent,
    }


@router.post("/api/auth/verify/email", response_model=VerifyStatus)
def verify_change_email(
    body: EmailBody, user: User = Depends(pending_user), _: None = Depends(limit_verify)
) -> JsonObject:
    """Fixes a typo in the address before the first confirmation."""
    email = clean_email(body.email)
    if email == user["email"]:
        raise HTTPException(400, "Esse já é o e-mail informado no cadastro.")
    try:
        changed = db.set_unverified_email(user["id"], email)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if changed is None:
        raise HTTPException(404, "Conta não encontrada.")
    sent, wait = _send_code(changed, "signup", email, strict=False, respect_wait=False)
    return {
        "email": email,
        "masked_email": mask_email(email),
        "resend_after": wait,
        "has_code": True,
        "email_sent": sent,
    }


# --- Sign-in ---


@router.post("/api/auth/login")
def login(body: LoginBody, _: None = Depends(limit_auth)) -> Any:
    email = clean_email(body.email)
    if len(body.password or "") < 8 or len(body.password) > rules.PASSWORD_MAX:
        raise HTTPException(401, "E-mail ou senha incorretos.")
    if login_failures.blocked(email):
        raise HTTPException(429, "Muitas tentativas de entrar. Espere alguns minutos e tente de novo.")
    found = db.get_user_by_email(email)
    if found is None or not verify_password(body.password, found["password_hash"]):
        login_failures.record(email)
        raise HTTPException(401, "E-mail ou senha incorretos.")
    login_failures.clear(email)
    if not found["email_verified"]:
        sent, wait = _send_code(found, "signup", found["email"], strict=False)
        db.commit_request()
        return JSONResponse(
            status_code=403,
            content={
                "detail": _NOT_VERIFIED,
                "code": "email_not_verified",
                **_pending_response(found, email_sent=sent, resend_after=wait),
            },
        )
    if password_needs_rehash(found["password_hash"]):
        db.set_password_hash(found["id"], hash_password(body.password))
    return auth_payload(found, remember=body.remember)


# --- Password recovery ---


@router.post("/api/auth/password/forgot", status_code=202, response_model=Ack)
def forgot_password(body: EmailBody, background: BackgroundTasks, _: None = Depends(limit_forgot)) -> JsonObject:
    # The answer is the same whether or not an account exists, and the mail goes out after it.
    email = clean_email(body.email)
    if forgot_email_limiter.allow(email):
        found = db.get_user_by_email(email)
        if found is not None:
            token = new_reset_token()
            db.create_password_reset(found["id"], token_digest(token), reset_expiry())
            db.commit_request()
            message = password_reset_email(
                f"{web_base()}/redefinir-senha#t={token}", name=_greeting_name(found), web=web_base()
            )
            background.add_task(
                send_account_email,
                found["email"],
                message,
                kind="password-reset",
                user_id=found["id"],
                idempotency_key=f"account-reset/{token_digest(token)[:32]}",
            )
    return {"ok": True}


def _reset_user(token: str | None) -> User:
    unavailable = HTTPException(404, "Este link não vale mais. Peça um novo.")
    if not token or len(token) > 200:
        raise unavailable
    user_id = db.password_reset_user(token_digest(token))
    user = db.get_user(user_id) if user_id else None
    if user is None:
        raise unavailable
    return user


@router.post("/api/auth/password/reset/check", response_model=Ack)
def reset_check(body: ResetCheckBody, _: None = Depends(limit_verify)) -> JsonObject:
    _reset_user(body.token)
    return {"ok": True}


@router.post("/api/auth/password/reset", response_model=Ack)
def reset_password(body: ResetBody, _: None = Depends(limit_verify)) -> JsonObject:
    user = _reset_user(body.token)
    password = rules.clean_new_password(body.password, email=user["email"])
    assert body.token is not None
    # The link is spent only now, so a weak password does not burn it.
    if db.consume_password_reset(token_digest(body.token)) != user["id"]:
        raise HTTPException(404, "Este link não vale mais. Peça um novo.")
    stored = db.replace_password(user["id"], hash_password(password))
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    # Opening the link proves control of the address, so it also confirms an e-mail still pending.
    confirmed = db.mark_email_verified(user["id"]) or stored
    login_failures.clear(confirmed["email"])
    db.commit_request()
    notify_password_changed(confirmed)
    return {"ok": True}


# --- Profile ---


def _profile_response(user: User) -> JsonObject:
    address = db.get_address(user["id"])
    cipher = db.get_cpf_cipher(user["id"]) if user["has_cpf"] else None
    masked = None
    if cipher:
        try:
            masked = pii.mask_cpf(pii.decrypt_cpf(cipher, user["id"]))
        except Exception:
            masked = None
    return {
        "email": user["email"],
        "email_verified": user["email_verified"],
        "pending_email": db.pending_email_change(user["id"]),
        "display_name": user["display_name"],
        "full_name": user["full_name"],
        "birth_date": user["birth_date"],
        "gender": user["gender"],
        "cpf_masked": masked,
        "address": (
            {
                "country": address["country"],
                "postal_code": address["postal_code"],
                "state": address["state"],
                "city": address["city"],
                "district": address["district"],
                "street": address["street"],
                "number": address["number"],
                "complement": address["complement"],
            }
            if address is not None
            else None
        ),
        "profile_complete": user["profile_complete"],
        "terms_version": user["terms_version"],
        "privacy_version": user["privacy_version"],
    }


@router.get("/api/me/profile", response_model=ProfileResponse)
def get_profile(user: User = Depends(current_user)) -> JsonObject:
    return _profile_response(user)


@router.patch("/api/me/profile", response_model=ProfileResponse)
def patch_profile(
    body: ProfileUpdate, user: User = Depends(current_user), _: None = Depends(limit_account)
) -> JsonObject:
    sent = body.model_fields_set
    full_name = rules.clean_full_name(body.full_name) if "full_name" in sent else None
    birth_date = rules.clean_birth_date(body.birth_date) if "birth_date" in sent else None
    gender = rules.clean_gender(body.gender) if "gender" in sent else None
    cpf: str | None = None
    if "cpf" in sent:
        if user["has_cpf"]:
            raise HTTPException(403, "O CPF não pode ser alterado depois de cadastrado.")
        cpf = rules.clean_cpf(body.cpf)
        address = db.get_address(user["id"])
        if address is not None and address["country"] != "BR":
            raise HTTPException(400, "O CPF é só para quem mora no Brasil.")
        _require_password(user, body.password, status=400)
    stored: User | None = db.set_profile(user["id"], full_name=full_name, birth_date=birth_date, gender=gender)
    if cpf is not None:
        try:
            stored = db.set_cpf(user["id"], pii.encrypt_cpf(cpf, user["id"]), pii.cpf_lookup(cpf))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    return _profile_response(stored)


@router.put("/api/me/address", response_model=ProfileResponse)
def put_address(body: AddressBody, user: User = Depends(current_user), _: None = Depends(limit_account)) -> JsonObject:
    address = rules.clean_address(body.model_dump())
    stored = db.set_address(user["id"], address)
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    return _profile_response(stored)


# --- E-mail change ---


@router.post("/api/me/email", status_code=202, response_model=EmailChangeStarted)
def start_email_change(
    body: EmailChangeBody, user: User = Depends(current_user), _: None = Depends(limit_account)
) -> JsonObject:
    email = clean_email(body.email)
    _require_password(user, body.password)
    if email == user["email"]:
        raise HTTPException(400, "Esse já é o seu e-mail.")
    if db.get_user_by_email(email) is not None:
        raise HTTPException(409, "Este e-mail já tem uma conta.")
    sent, wait = _send_code(user, "email_change", email, strict=True)
    return {"pending_email": email, "masked_email": mask_email(email), "resend_after": wait, "email_sent": sent}


@router.post("/api/me/email/confirm", response_model=AuthResponse)
def confirm_email_change(
    body: CodeBody,
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    _: None = Depends(limit_verify),
) -> JsonObject:
    new_email = _check_code(user, "email_change", body.code)
    old_email = user["email"]
    try:
        stored = db.set_user_email(user["id"], new_email)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    db.commit_request()
    notice = email_changed_notice_email(new_email, name=_greeting_name(stored), web=web_base())
    send_account_email(
        old_email,
        notice,
        kind="email-changed",
        user_id=user["id"],
        idempotency_key=f"account-email-changed/{user['id']}/{uuid4().hex}",
    )
    return auth_payload(stored, remember=remembered(authorization))
