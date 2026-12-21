"""Encryption of stored source credentials (refresh tokens, secrets).

Uses Fernet (AES-128-CBC + HMAC-SHA256) with a key derived via HKDF from
``PAPERLESS_SOURCES_SECRET_KEY`` (fallback ``SECRET_KEY``).
"""

from __future__ import annotations

import base64
import json
from typing import Any

from cryptography.fernet import Fernet
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from sources import conf

_INFO = b"paperless-ngx sources credentials v1"


class CredentialsError(Exception):
    """Stored credentials cannot be decrypted (e.g. the secret key changed)."""


def _fernet(secret: str | None = None) -> Fernet:
    material = (secret if secret is not None else conf.secret_key()).encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(
        material,
    )
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(data: dict[str, Any], secret: str | None = None) -> str:
    """Encrypt a JSON-serializable dict into an ASCII token."""
    payload = json.dumps(data, separators=(",", ":"), sort_keys=True).encode()
    return _fernet(secret).encrypt(payload).decode("ascii")


def decrypt(token: str, secret: str | None = None) -> dict[str, Any]:
    """Decrypt a token created by :func:`encrypt`. Empty token -> ``{}``."""
    if not token:
        return {}
    try:
        payload = _fernet(secret).decrypt(token.encode("ascii"))
    except (InvalidToken, ValueError) as exc:
        msg = "Stored source credentials cannot be decrypted"
        raise CredentialsError(msg) from exc
    return json.loads(payload)
