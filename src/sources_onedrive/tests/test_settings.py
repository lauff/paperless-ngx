"""PAPERLESS_SOURCES_ONEDRIVE_* environment parsing and resolved settings."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import pytest

import paperless.settings.sources as sources_settings
from sources_onedrive import conf

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

KEYS = (
    "CLIENT_ID",
    "CLIENT_SECRET",
    "TENANT",
    "UPLOAD",
    "MAX_RETRIES",
    "MAX_RETRY_WAIT",
    "MAX_CONCURRENCY",
    "TIMEOUT",
    "WEBHOOK_URL",
)


@pytest.fixture
def reload_settings(monkeypatch: pytest.MonkeyPatch):
    for key in KEYS:
        monkeypatch.delenv(f"PAPERLESS_SOURCES_ONEDRIVE_{key}", raising=False)

    def _reload():
        return importlib.reload(sources_settings)

    yield _reload
    monkeypatch.undo()
    importlib.reload(sources_settings)


class TestEnvironment:
    def test_defaults(self, reload_settings) -> None:
        mod = reload_settings()
        assert mod.SOURCES_ONEDRIVE_CLIENT_ID == ""
        assert mod.SOURCES_ONEDRIVE_CLIENT_SECRET == ""
        assert mod.SOURCES_ONEDRIVE_TENANT == "common"
        assert mod.SOURCES_ONEDRIVE_UPLOAD is False
        assert mod.SOURCES_ONEDRIVE_MAX_RETRIES == 5
        assert mod.SOURCES_ONEDRIVE_MAX_RETRY_WAIT == 120
        assert mod.SOURCES_ONEDRIVE_MAX_CONCURRENCY == 4
        assert mod.SOURCES_ONEDRIVE_TIMEOUT == 60
        assert mod.SOURCES_ONEDRIVE_WEBHOOK_URL == ""

    def test_values(self, reload_settings, monkeypatch: pytest.MonkeyPatch) -> None:
        env = {
            "CLIENT_ID": "cid",
            "CLIENT_SECRET": "sec",
            "TENANT": "contoso.onmicrosoft.com",
            "UPLOAD": "true",
            "MAX_RETRIES": "2",
            "MAX_RETRY_WAIT": "30",
            "MAX_CONCURRENCY": "8",
            "TIMEOUT": "10",
            "WEBHOOK_URL": "https://p.example/api/sources/onedrive/webhook/",
        }
        for key, value in env.items():
            monkeypatch.setenv(f"PAPERLESS_SOURCES_ONEDRIVE_{key}", value)
        mod = reload_settings()
        assert mod.SOURCES_ONEDRIVE_CLIENT_ID == "cid"
        assert mod.SOURCES_ONEDRIVE_CLIENT_SECRET == "sec"
        assert mod.SOURCES_ONEDRIVE_TENANT == "contoso.onmicrosoft.com"
        assert mod.SOURCES_ONEDRIVE_UPLOAD is True
        assert mod.SOURCES_ONEDRIVE_MAX_RETRIES == 2
        assert mod.SOURCES_ONEDRIVE_MAX_RETRY_WAIT == 30
        assert mod.SOURCES_ONEDRIVE_MAX_CONCURRENCY == 8
        assert mod.SOURCES_ONEDRIVE_TIMEOUT == 10
        assert mod.SOURCES_ONEDRIVE_WEBHOOK_URL.endswith("/onedrive/webhook/")

    def test_exported(self) -> None:
        for key in KEYS:
            assert f"SOURCES_ONEDRIVE_{key}" in sources_settings.__all__


class TestConf:
    def test_configured(self, settings: Settings) -> None:
        assert conf.configured()
        settings.SOURCES_ONEDRIVE_CLIENT_ID = ""
        assert not conf.configured()

    def test_bounds(self, settings: Settings) -> None:
        settings.SOURCES_ONEDRIVE_MAX_RETRIES = 0
        settings.SOURCES_ONEDRIVE_MAX_CONCURRENCY = -1
        settings.SOURCES_ONEDRIVE_MAX_RETRY_WAIT = -5
        settings.SOURCES_ONEDRIVE_TIMEOUT = 0
        settings.SOURCES_ONEDRIVE_TENANT = ""
        assert conf.max_retries() == 1
        assert conf.max_concurrency() == 1
        assert conf.max_retry_wait() == 0
        assert conf.timeout() == 1
        assert conf.tenant() == "common"

    def test_none_falls_back(self, settings: Settings) -> None:
        settings.SOURCES_ONEDRIVE_TIMEOUT = None
        assert conf.timeout() == 60

    def test_scopes(self, settings: Settings) -> None:
        assert "Files.Read.All" in conf.scopes()
        settings.SOURCES_ONEDRIVE_UPLOAD = True
        assert "Files.ReadWrite.All" in conf.scopes()
        assert "offline_access" in conf.scopes()
