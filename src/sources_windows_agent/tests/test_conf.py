"""``PAPERLESS_SOURCES_AGENT_*`` settings."""

from __future__ import annotations

import datetime
import importlib
from typing import TYPE_CHECKING

import pytest  # noqa: TC002 - fixtures need it at runtime

from paperless.settings import sources as sources_settings
from sources_windows_agent import conf

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings


def test_defaults(settings: Settings) -> None:
    assert conf.heartbeat_interval() == 30
    assert conf.request_timeout() == 30.0
    assert conf.stream_timeout() == 60.0
    assert conf.allow_insecure() is False
    assert conf.token_rotation_age() == datetime.timedelta(days=30)
    assert conf.pairing_code_lifetime() == datetime.timedelta(minutes=10)
    assert conf.offline_after() == datetime.timedelta(seconds=90)


def test_overrides_and_bounds(settings: Settings) -> None:
    settings.SOURCES_AGENT_HEARTBEAT_INTERVAL = 1
    settings.SOURCES_AGENT_TOKEN_ROTATION_DAYS = 0
    settings.SOURCES_AGENT_PAIRING_CODE_MINUTES = 0
    settings.PAPERLESS_URL = "https://p.example/"
    assert conf.heartbeat_interval() == 5
    assert conf.token_rotation_age() is None
    assert conf.pairing_code_lifetime() == datetime.timedelta(minutes=10)
    assert conf.public_base_url() == "https://p.example"


def test_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPERLESS_SOURCES_AGENT_ALLOW_INSECURE", "true")
    monkeypatch.setenv("PAPERLESS_SOURCES_AGENT_HEARTBEAT_INTERVAL", "45")
    monkeypatch.setenv("PAPERLESS_SOURCES_AGENT_TOKEN_ROTATION_DAYS", "7")
    try:
        module = importlib.reload(sources_settings)
        assert module.SOURCES_AGENT_ALLOW_INSECURE is True
        assert module.SOURCES_AGENT_HEARTBEAT_INTERVAL == 45
        assert module.SOURCES_AGENT_TOKEN_ROTATION_DAYS == 7
        assert "SOURCES_AGENT_STREAM_TIMEOUT" in module.__all__
    finally:
        monkeypatch.undo()
        importlib.reload(sources_settings)
