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


#: Accepted values of ``PAPERLESS_SOURCES_UPLOAD_APPROVAL``.
UPLOAD_APPROVAL_MODES = ("inbox", "immediate", "manual")


def upload_enabled() -> bool:
    """Whether new uploads are written back to a source (outbox, #45).

    Needs the sources app to be enabled as well: without syncing, an uploaded
    file would never be indexed in its source.
    """
    return enabled() and bool(getattr(settings, "SOURCES_UPLOAD_ENABLED", False))


def upload_approval() -> str:
    """``inbox`` (default), ``immediate`` or ``manual``; unknown values fall
    back to ``inbox``, the safest automatic mode."""
    value = str(getattr(settings, "SOURCES_UPLOAD_APPROVAL", "inbox") or "inbox")
    value = value.strip().lower()
    return value if value in UPLOAD_APPROVAL_MODES else "inbox"


def upload_default_path() -> str:
    """Target template for uploads without a storage path ("" = none)."""
    return str(getattr(settings, "SOURCES_UPLOAD_DEFAULT_PATH", "") or "").strip()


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
