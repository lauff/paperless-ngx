"""Device tokens and pairing codes.

Tokens and codes are only ever stored as SHA-256 hashes. Device tokens carry
256 bits of randomness, so a plain hash is enough (no password hashing).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

#: Crockford Base32 alphabet (no I, L, O, U).
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CROCKFORD_ALIASES = str.maketrans({"I": "1", "L": "1", "O": "0"})
#: Length of a pairing code without separator.
CODE_LENGTH = 8


def new_device_token() -> str:
    """256 random bits, base64url without padding (43 characters)."""
    return secrets.token_urlsafe(32)


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def secrets_match(value: str, stored_hash: str) -> bool:
    """Constant-time comparison of ``value`` with a stored hash."""
    if not value or not stored_hash:
        return False
    return hmac.compare_digest(hash_secret(value), stored_hash)


def new_pairing_code() -> str:
    """8 random Crockford Base32 characters (40 bits), e.g. ``K3M9QX2A``."""
    return "".join(secrets.choice(CROCKFORD) for _ in range(CODE_LENGTH))


def normalize_pairing_code(raw: str) -> str | None:
    """Canonical form of a typed code, or ``None`` if it cannot be one.

    Separators and spaces are ignored, case does not matter and the usual
    Crockford aliases apply (``I``/``L`` = ``1``, ``O`` = ``0``).
    """
    if not isinstance(raw, str):
        return None
    cleaned = "".join(ch for ch in raw.upper() if ch not in "- \t").translate(
        _CROCKFORD_ALIASES,
    )
    if len(cleaned) != CODE_LENGTH or any(ch not in CROCKFORD for ch in cleaned):
        return None
    return cleaned


def format_pairing_code(code: str) -> str:
    """Display form ``ABCD-EFGH``."""
    half = CODE_LENGTH // 2
    return f"{code[:half]}-{code[half:]}"
