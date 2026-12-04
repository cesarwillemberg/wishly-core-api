"""Password hashing and JWT sessions."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError
from fastapi import Header, HTTPException

from app import db
from app.rows import User

# OWASP minimum. The library default (64 MiB, parallelism 4) takes about a
# second and a half on Render's small instance.
_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_ALGORITHM = "HS256"
_TOKEN_DAYS = 30
# Signing in without "Manter conectado": the web also drops the cookie when the browser closes.
SHORT_SESSION_HOURS = 12
# Lets a new account reach only the e-mail confirmation routes, nothing else.
_PENDING_SCOPE = "verify"
_PENDING_HOURS = 1


def jwt_secret() -> str:
    secret = (os.environ.get("JWT_SECRET") or "").strip()
    if len(secret) < 16:
        raise RuntimeError("Defina JWT_SECRET com pelo menos 16 caracteres.")
    return secret


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


def issue_token(user_id: str, email: str, token_version: int = 0, *, remember: bool = True) -> str:
    """A session token. `remember=True` (the default, what the app and the extension get) lasts 30 days."""
    now = datetime.now(timezone.utc)
    lifetime = timedelta(days=_TOKEN_DAYS) if remember else timedelta(hours=SHORT_SESSION_HOURS)
    payload = {
        "sub": user_id,
        "email": email,
        "tv": int(token_version),
        "rm": bool(remember),
        "iat": int(now.timestamp()),
        "exp": int((now + lifetime).timestamp()),
    }
    return jwt.encode(payload, jwt_secret(), algorithm=_ALGORITHM)


def remembered(authorization: str | None) -> bool:
    """Whether this session was opened with "Manter conectado". Tokens from before it existed count as yes."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return True
    try:
        payload = jwt.decode(authorization.split(" ", 1)[1].strip(), jwt_secret(), algorithms=[_ALGORITHM])
    except jwt.PyJWTError:
        return True
    return payload.get("rm", True) is not False


def issue_pending_token(user_id: str, token_version: int = 0) -> str:
    """Proof that this person just signed up or tried to sign in, good only to confirm the e-mail."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "scope": _PENDING_SCOPE,
        "tv": int(token_version),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=_PENDING_HOURS)).timestamp()),
    }
    return jwt.encode(payload, jwt_secret(), algorithm=_ALGORITHM)


def _user_from_token(authorization: str | None, *, pending: bool) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Faça login para continuar.")
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = jwt.decode(token, jwt_secret(), algorithms=[_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "Sessão inválida. Entre de novo.") from exc
    # A pending token opens only the confirmation routes, and a session token never opens them.
    if (payload.get("scope") == _PENDING_SCOPE) != pending:
        raise HTTPException(401, "Sessão inválida. Entre de novo.")
    user_id = payload.get("sub")
    if not isinstance(user_id, str):
        raise HTTPException(401, "Sessão inválida. Entre de novo.")
    user = db.get_user(user_id)
    if user is None:
        raise HTTPException(401, "Sessão inválida. Entre de novo.")
    claimed = payload.get("tv", 0)
    try:
        claimed = int(claimed)
    except (TypeError, ValueError):
        claimed = 0
    if claimed != user["token_version"]:
        raise HTTPException(401, "Sessão inválida. Entre de novo.")
    return user


def current_user(authorization: str | None = Header(default=None)) -> User:
    user = _user_from_token(authorization, pending=False)
    if not user["email_verified"]:
        raise HTTPException(403, "Confirme seu e-mail para continuar.")
    return user


def optional_account(authorization: str | None = Header(default=None)) -> User | None:
    """The signed-in, confirmed account, or None. Never refuses: for routes that also work without one."""
    if not authorization:
        return None
    try:
        user = _user_from_token(authorization, pending=False)
    except HTTPException:
        return None
    return user if user["email_verified"] else None


def pending_user(authorization: str | None = Header(default=None)) -> User:
    """The account waiting for its e-mail code. Once confirmed, the pending token stops working."""
    user = _user_from_token(authorization, pending=True)
    if user["email_verified"]:
        raise HTTPException(401, "Sessão inválida. Entre de novo.")
    return user
