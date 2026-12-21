"""Environment parsing of the PAPERLESS_SOURCES_* settings."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import pytest

import paperless.settings.sources as sources_settings

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def reload_settings(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "PAPERLESS_SOURCES_ENABLED",
        "PAPERLESS_SOURCES_TMP_DIR",
        "PAPERLESS_SOURCES_SECRET_KEY",
        "PAPERLESS_SOURCES_CACHE_MAX_MB",
        "PAPERLESS_SOURCES_CACHE_TTL_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    def _reload():
        return importlib.reload(sources_settings)

    yield _reload
    monkeypatch.undo()
    importlib.reload(sources_settings)


class TestSourcesSettings:
    def test_defaults(self, reload_settings) -> None:
        mod = reload_settings()
        assert mod.SOURCES_ENABLED is False
        assert mod.SOURCES_TMP_DIR is None
        assert mod.SOURCES_SECRET_KEY is None
        assert mod.SOURCES_CACHE_MAX_MB == 0
        assert mod.SOURCES_CACHE_TTL_SECONDS == 300

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param("true", True, id="true"),
            pytest.param("1", True, id="one"),
            pytest.param("yes", True, id="yes"),
            pytest.param("false", False, id="false"),
            pytest.param("0", False, id="zero"),
        ],
    )
    def test_enabled(
        self,
        reload_settings,
        monkeypatch: pytest.MonkeyPatch,
        value: str,
        expected: bool,  # noqa: FBT001
    ) -> None:
        monkeypatch.setenv("PAPERLESS_SOURCES_ENABLED", value)
        assert reload_settings().SOURCES_ENABLED is expected

    def test_explicit_values(
        self,
        reload_settings,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("PAPERLESS_SOURCES_TMP_DIR", str(tmp_path / "tmp"))
        monkeypatch.setenv("PAPERLESS_SOURCES_SECRET_KEY", "s3cret")
        monkeypatch.setenv("PAPERLESS_SOURCES_CACHE_MAX_MB", "512")
        monkeypatch.setenv("PAPERLESS_SOURCES_CACHE_TTL_SECONDS", "60")
        mod = reload_settings()
        assert (tmp_path / "tmp").resolve() == mod.SOURCES_TMP_DIR
        assert mod.SOURCES_SECRET_KEY == "s3cret"
        assert mod.SOURCES_CACHE_MAX_MB == 512
        assert mod.SOURCES_CACHE_TTL_SECONDS == 60

    def test_empty_secret_key_is_none(
        self,
        reload_settings,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PAPERLESS_SOURCES_SECRET_KEY", "")
        assert reload_settings().SOURCES_SECRET_KEY is None

    def test_exported_into_django_settings(self) -> None:
        from django.conf import settings

        for name in sources_settings.__all__:
            assert hasattr(settings, name), name
