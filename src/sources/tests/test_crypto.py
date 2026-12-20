"""Credential encryption."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sources import crypto

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings


class TestCrypto:
    def test_roundtrip(self) -> None:
        data = {"refresh_token": "r-123", "nested": {"a": [1, 2]}}
        token = crypto.encrypt(data)
        assert "r-123" not in token
        assert crypto.decrypt(token) == data

    def test_tokens_are_randomized(self) -> None:
        assert crypto.encrypt({"a": 1}) != crypto.encrypt({"a": 1})

    def test_empty_token_is_empty_dict(self) -> None:
        assert crypto.decrypt("") == {}

    def test_wrong_key_fails(self) -> None:
        token = crypto.encrypt({"a": 1}, secret="one")
        with pytest.raises(crypto.CredentialsError):
            crypto.decrypt(token, secret="two")

    def test_garbage_fails(self) -> None:
        with pytest.raises(crypto.CredentialsError):
            crypto.decrypt("not-a-fernet-token")
        with pytest.raises(crypto.CredentialsError):
            crypto.decrypt("ünïcode")

    def test_uses_sources_secret_key_then_secret_key(self, settings: Settings) -> None:
        settings.SECRET_KEY = "django"
        settings.SOURCES_SECRET_KEY = None
        token = crypto.encrypt({"a": 1})
        assert crypto.decrypt(token, secret="django") == {"a": 1}
        settings.SOURCES_SECRET_KEY = "dedicated"
        token = crypto.encrypt({"a": 2})
        assert crypto.decrypt(token, secret="dedicated") == {"a": 2}
        with pytest.raises(crypto.CredentialsError):
            crypto.decrypt(token, secret="django")
