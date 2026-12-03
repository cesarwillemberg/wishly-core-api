"""Encryption for the personal documents the API keeps (today only the CPF).

The CPF is stored encrypted with AES-GCM under a key derived from `WISHLY_PII_KEY`, with the
account id as associated data, so a ciphertext copied to another row does not decrypt. A second
key derived from the same secret makes `cpf_lookup`, an HMAC that lets the database refuse a CPF
already used by another account without ever holding the number itself.

`WISHLY_PII_KEY` is separate from `JWT_SECRET` on purpose: rotating the session secret signs
everybody out, but must never make stored documents unreadable.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_MIN_SECRET = 32
_VERSION = "v1"


class PiiKeyMissing(RuntimeError):
    """`WISHLY_PII_KEY` is not set or is too short."""


def _secret() -> bytes:
    secret = (os.environ.get("WISHLY_PII_KEY") or "").strip()
    if len(secret) < _MIN_SECRET:
        raise PiiKeyMissing(f"Defina WISHLY_PII_KEY com pelo menos {_MIN_SECRET} caracteres.")
    return secret.encode()


def configured() -> bool:
    try:
        _secret()
    except PiiKeyMissing:
        return False
    return True


def require() -> None:
    """Called at start-up, like `jwt_secret()`, so a missing key stops the deploy instead of one sign-up."""
    _secret()


def _derive(purpose: bytes) -> bytes:
    return hmac.new(_secret(), purpose, hashlib.sha256).digest()


def cpf_lookup(cpf: str) -> str:
    """Deterministic HMAC of the 11 digits, for the unique index."""
    return hmac.new(_derive(b"wishly-cpf-lookup-v1"), cpf.encode(), hashlib.sha256).hexdigest()


def encrypt_cpf(cpf: str, user_id: str) -> str:
    nonce = secrets.token_bytes(12)
    sealed = AESGCM(_derive(b"wishly-cpf-cipher-v1")).encrypt(nonce, cpf.encode(), f"cpf|{user_id}".encode())
    return f"{_VERSION}:" + base64.urlsafe_b64encode(nonce + sealed).decode()


def decrypt_cpf(stored: str, user_id: str) -> str:
    version, _, payload = stored.partition(":")
    if version != _VERSION:
        raise ValueError("unknown cpf cipher version")
    raw = base64.urlsafe_b64decode(payload.encode())
    plain = AESGCM(_derive(b"wishly-cpf-cipher-v1")).decrypt(raw[:12], raw[12:], f"cpf|{user_id}".encode())
    return plain.decode()


def mask_cpf(cpf: str) -> str:
    """`***.456.789-**`: enough for the person to recognize it, useless to anyone else."""
    return f"***.{cpf[3:6]}.{cpf[6:9]}-**"
