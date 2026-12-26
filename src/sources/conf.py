"""Resolved settings of the sources app.

``paperless.settings.sources`` only reads the environment. Fallbacks that
depend on other settings are applied here, at call time, so tests can
override them with ``settings`` fixtures.
"""

from __future__ import annotations

from pathlib import Path

from django.conf import settings


def enabled() -> bool:
    """Whether syncing of external sources is switched on."""
    return bool(getattr(settings, "SOURCES_ENABLED", False))


def tmp_dir() -> Path:
    """Directory for temporary copies of external originals.

    Defaults to ``<SCRATCH_DIR>/sources``. It is never a source root and never
    inside ``MEDIA_ROOT``.
    """
    configured = getattr(settings, "SOURCES_TMP_DIR", None)
    if configured:
        return Path(configured)
    return Path(settings.SCRATCH_DIR) / "sources"


def secret_key() -> str:
    """Key material for encrypting stored credentials."""
    return getattr(settings, "SOURCES_SECRET_KEY", None) or settings.SECRET_KEY


def cache_max_bytes() -> int:
    """Upper bound of the fetched-originals cache; 0 means disabled."""
    return max(0, int(getattr(settings, "SOURCES_CACHE_MAX_MB", 0) or 0)) * 1024 * 1024


def cache_ttl_seconds() -> int:
    return max(0, int(getattr(settings, "SOURCES_CACHE_TTL_SECONDS", 300) or 0))


def ignore_deleted() -> bool:
    return bool(getattr(settings, "SOURCES_IGNORE_DELETED", True))


def state_dir() -> Path:
    """Directory for adapter state that is too large for the DB cursor
    (e.g. snapshots of local folders). ``<DATA_DIR>/sources``."""
    return Path(settings.DATA_DIR) / "sources"


def upload_default_path() -> str:
    """Target template for uploads without a storage path ("" = none)."""
    return str(getattr(settings, "SOURCES_UPLOAD_DEFAULT_PATH", "") or "").strip()


def date_from_filename() -> bool:
    """Whether new files take their creation date from a name like 20261226_x."""
    return bool(getattr(settings, "SOURCES_DATE_FROM_FILENAME", True))


def confirm_file_changes_above() -> int:
    """Files one change may rename or move without a confirmation; 0 = any."""
    value = getattr(settings, "SOURCES_CONFIRM_FILE_CHANGES_ABOVE", 50)
    return max(0, int(value or 0))


def consume_concurrency() -> int:
    """Backlog files consumed at the same time (at least 1).

    Without ``PAPERLESS_SOURCES_CONSUME_CONCURRENCY`` it follows the Celery
    worker count (``PAPERLESS_TASK_WORKERS``): one worker less, so syncs,
    uploads and documents from other inputs are not stuck behind the
    backlog, but at least 2, so the next file is already queued.
    """
    value = getattr(settings, "SOURCES_CONSUME_CONCURRENCY", None)
    if value is None:
        workers = int(getattr(settings, "CELERY_WORKER_CONCURRENCY", 1) or 1)
        return max(2, workers - 1)
    return max(1, int(value or 1))


def max_attempts() -> int:
    """Attempts per backlog file before it is marked failed (at least 1)."""
    return max(1, int(getattr(settings, "SOURCES_MAX_ATTEMPTS", 3) or 1))
