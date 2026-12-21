"""Resolved settings in sources.conf."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sources import conf

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings


class TestConf:
    def test_enabled_follows_setting(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = False
        assert conf.enabled() is False
        settings.SOURCES_ENABLED = True
        assert conf.enabled() is True

    def test_tmp_dir_defaults_to_scratch(
        self,
        settings: Settings,
        tmp_path: Path,
    ) -> None:
        settings.SCRATCH_DIR = tmp_path / "scratch"
        settings.SOURCES_TMP_DIR = None
        assert conf.tmp_dir() == tmp_path / "scratch" / "sources"

    def test_tmp_dir_explicit(self, settings: Settings, tmp_path: Path) -> None:
        settings.SOURCES_TMP_DIR = tmp_path / "custom"
        assert conf.tmp_dir() == tmp_path / "custom"

    def test_secret_key_fallback(self, settings: Settings) -> None:
        settings.SECRET_KEY = "django-secret"
        settings.SOURCES_SECRET_KEY = None
        assert conf.secret_key() == "django-secret"
        settings.SOURCES_SECRET_KEY = "sources-secret"
        assert conf.secret_key() == "sources-secret"

    def test_cache_limits(self, settings: Settings) -> None:
        settings.SOURCES_CACHE_MAX_MB = 0
        assert conf.cache_max_bytes() == 0
        settings.SOURCES_CACHE_MAX_MB = 2
        assert conf.cache_max_bytes() == 2 * 1024 * 1024
        settings.SOURCES_CACHE_MAX_MB = -5
        assert conf.cache_max_bytes() == 0
        settings.SOURCES_CACHE_TTL_SECONDS = 42
        assert conf.cache_ttl_seconds() == 42

    def test_consume_concurrency_follows_task_workers(
        self,
        settings: Settings,
    ) -> None:
        settings.SOURCES_CONSUME_CONCURRENCY = None
        settings.CELERY_WORKER_CONCURRENCY = 1
        assert conf.consume_concurrency() == 2
        settings.CELERY_WORKER_CONCURRENCY = 3
        assert conf.consume_concurrency() == 2
        settings.CELERY_WORKER_CONCURRENCY = 6
        assert conf.consume_concurrency() == 5

    def test_consume_concurrency_explicit(self, settings: Settings) -> None:
        settings.CELERY_WORKER_CONCURRENCY = 8
        settings.SOURCES_CONSUME_CONCURRENCY = 3
        assert conf.consume_concurrency() == 3
        settings.SOURCES_CONSUME_CONCURRENCY = 0
        assert conf.consume_concurrency() == 1
