"""Device tokens and pairing codes."""

from __future__ import annotations

import pytest

from sources_windows_agent import tokens


def test_device_token_has_256_bits() -> None:
    token = tokens.new_device_token()
    assert len(token) == 43
    assert set(token) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_",
    )
    assert tokens.new_device_token() != token


def test_hash_and_match() -> None:
    token = tokens.new_device_token()
    stored = tokens.hash_secret(token)
    assert stored != token
    assert len(stored) == 64
    assert tokens.secrets_match(token, stored)
    assert not tokens.secrets_match(token + "x", stored)
    assert not tokens.secrets_match("", stored)
    assert not tokens.secrets_match(token, "")


def test_pairing_code_alphabet() -> None:
    for _ in range(50):
        code = tokens.new_pairing_code()
        assert len(code) == 8
        assert set(code) <= set(tokens.CROCKFORD)
        assert not set(code) & set("ILOU")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ABCD-EFGH", "ABCDEFGH"),
        ("abcd efgh", "ABCDEFGH"),
        ("  abcdefgh ", "ABCDEFGH"),
        ("ABCD-EFGO", "ABCDEFG0"),
        ("iLoo-1234", "1100" + "1234"),
        ("ABCD-EFG", None),
        ("ABCD-EFGHJ", None),
        ("ABCD-EFGU", None),
        ("ABCD_EFGH", None),
        ("", None),
    ],
)
def test_normalize_pairing_code(raw: str, expected: str | None) -> None:
    assert tokens.normalize_pairing_code(raw) == expected


def test_normalize_rejects_non_strings() -> None:
    assert tokens.normalize_pairing_code(None) is None  # type: ignore[arg-type]


def test_format_pairing_code() -> None:
    assert tokens.format_pairing_code("ABCDEFGH") == "ABCD-EFGH"
