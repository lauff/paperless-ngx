"""Settings for the index-only ``sources`` app of this fork.

Kept in a separate module so the upstream settings file only needs a single
import line. Values that depend on other settings (temp directory, secret key)
are resolved lazily in :mod:`sources.conf`, so this module only reads the
environment.
"""

import os
from pathlib import Path

from celery.schedules import crontab

from paperless.settings.parsers import get_bool_from_env
from paperless.settings.parsers import get_int_from_env
from paperless.settings.parsers import get_path_from_env

__all__ = [
    "SOURCES_AGENT_ALLOW_INSECURE",
    "SOURCES_AGENT_HEARTBEAT_INTERVAL",
    "SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE",
    "SOURCES_AGENT_PAIRING_CODE_MINUTES",
    "SOURCES_AGENT_REQUEST_TIMEOUT",
    "SOURCES_AGENT_STREAM_TIMEOUT",
    "SOURCES_AGENT_TOKEN_ROTATION_DAYS",
    "SOURCES_BEAT_SCHEDULE",
    "SOURCES_CACHE_MAX_MB",
    "SOURCES_CACHE_TTL_SECONDS",
    "SOURCES_CONSUME_CONCURRENCY",
    "SOURCES_ENABLED",
    "SOURCES_ENUM_NAME_OVERRIDES",
    "SOURCES_IGNORE_DELETED",
    "SOURCES_LOCAL_DEBOUNCE",
    "SOURCES_LOCAL_POLLING",
    "SOURCES_LOCAL_POLLING_INTERVAL",
    "SOURCES_LOCAL_WATCH",
    "SOURCES_MAX_ATTEMPTS",
    "SOURCES_ONEDRIVE_CLIENT_ID",
    "SOURCES_ONEDRIVE_CLIENT_SECRET",
    "SOURCES_ONEDRIVE_MAX_CONCURRENCY",
    "SOURCES_ONEDRIVE_MAX_RETRIES",
    "SOURCES_ONEDRIVE_MAX_RETRY_WAIT",
    "SOURCES_ONEDRIVE_TENANT",
    "SOURCES_ONEDRIVE_TIMEOUT",
    "SOURCES_ONEDRIVE_UPLOAD",
    "SOURCES_ONEDRIVE_WEBHOOK_URL",
    "SOURCES_PHOTO_MIN_WORDS",
    "SOURCES_PHOTO_OCR_TIMEOUT",
    "SOURCES_SECRET_KEY",
    "SOURCES_SYNC_CRON",
    "SOURCES_TMP_DIR",
    "SOURCES_UPLOAD_APPROVAL",
    "SOURCES_UPLOAD_CRON",
    "SOURCES_UPLOAD_DEFAULT_PATH",
    "SOURCES_UPLOAD_ENABLED",
]

# Master switch. When off, no source is synced and paperless behaves like upstream.
SOURCES_ENABLED: bool = get_bool_from_env("PAPERLESS_SOURCES_ENABLED", "false")

# Directory for temporary copies of external originals (OCR, downloads).
# Must be outside every source root and outside MEDIA_ROOT. Defaults to
# <SCRATCH_DIR>/sources when unset (see sources.conf.tmp_dir).
SOURCES_TMP_DIR: Path | None = get_path_from_env("PAPERLESS_SOURCES_TMP_DIR", None)

# Key used to encrypt stored credentials (refresh tokens). Falls back to SECRET_KEY.
SOURCES_SECRET_KEY: str | None = os.getenv("PAPERLESS_SOURCES_SECRET_KEY") or None

# Optional short-lived cache of fetched originals, so OCR and thumbnail
# generation do not download the same file twice. 0 disables the cache.
SOURCES_CACHE_MAX_MB: int = get_int_from_env("PAPERLESS_SOURCES_CACHE_MAX_MB", 0)
SOURCES_CACHE_TTL_SECONDS: int = get_int_from_env(
    "PAPERLESS_SOURCES_CACHE_TTL_SECONDS",
    300,
)

# When a document is deleted permanently (trash emptied), add its files to the
# ignore list of their drives, so the next sync does not index them again.
SOURCES_IGNORE_DELETED: bool = get_bool_from_env(
    "PAPERLESS_SOURCES_IGNORE_DELETED",
    "true",
)

# How often all active drives are synced (crontab, or "disable").
# Files from sources consumed at the same time (#35). The backlog of an
# initial indexing never occupies more workers than this. Unset: follows
# PAPERLESS_TASK_WORKERS (one worker less, at least 2), see sources.conf.
SOURCES_CONSUME_CONCURRENCY: int | None = get_int_from_env(
    "PAPERLESS_SOURCES_CONSUME_CONCURRENCY",
    None,
)
# Failed downloads/consumptions of one file before it is marked failed.
SOURCES_MAX_ATTEMPTS: int = get_int_from_env("PAPERLESS_SOURCES_MAX_ATTEMPTS", 3)
SOURCES_SYNC_CRON: str = os.getenv("PAPERLESS_SOURCES_SYNC_CRON", "*/5 * * * *")

# Photo heuristic (#36, enabled per drive): a new image that looks like a
# photo (camera EXIF etc.) is still indexed when a quick OCR pass finds at
# least this many words, e.g. a phone shot of a receipt.
SOURCES_PHOTO_MIN_WORDS: int = get_int_from_env("PAPERLESS_SOURCES_PHOTO_MIN_WORDS", 15)
# Seconds the OCR pass of the photo heuristic may take; on timeout the image
# is indexed.
SOURCES_PHOTO_OCR_TIMEOUT: int = get_int_from_env(
    "PAPERLESS_SOURCES_PHOTO_OCR_TIMEOUT",
    60,
)

# --- Upload path back to the sources (outbox), see _fork/UPLOADS.md ---

# Write new uploads (app, scanner, mail, API) once into a source. Off: uploads
# stay in paperless' own storage as upstream.
SOURCES_UPLOAD_ENABLED: bool = get_bool_from_env(
    "PAPERLESS_SOURCES_UPLOAD_ENABLED",
    "false",
)
# When an upload is released to its source: "inbox" (no inbox tag left),
# "immediate" (right after consumption) or "manual" (only via the API/UI).
SOURCES_UPLOAD_APPROVAL: str = (
    os.getenv("PAPERLESS_SOURCES_UPLOAD_APPROVAL", "inbox").strip().lower()
)
# Target template for uploads without a storage path, same syntax as a
# storage path with the drive short name as first segment. Empty: such
# uploads wait in the outbox until a storage path is set.
SOURCES_UPLOAD_DEFAULT_PATH: str = os.getenv(
    "PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH",
    "",
)

# How often the outbox is checked for approved uploads (crontab, or "disable").
# Approval is also picked up right away when a document is saved.
SOURCES_UPLOAD_CRON: str = os.getenv("PAPERLESS_SOURCES_UPLOAD_CRON", "*/5 * * * *")


# --- Local folder adapter, see _fork/ADAPTER.md ("Immediate changes") ---

# Watch local folders for changes and sync them right away (process
# ``sources_local_watch``). The periodic sync above stays the fallback.
SOURCES_LOCAL_WATCH: bool = get_bool_from_env("PAPERLESS_SOURCES_LOCAL_WATCH", "true")

# Force polling instead of file system events (inotify) for all local folders.
# Network file systems (SMB/CIFS, NFS, sshfs ...) are polled automatically.
SOURCES_LOCAL_POLLING: bool = get_bool_from_env(
    "PAPERLESS_SOURCES_LOCAL_POLLING",
    "false",
)

# Seconds between two polls of a polled folder.
SOURCES_LOCAL_POLLING_INTERVAL: int = get_int_from_env(
    "PAPERLESS_SOURCES_LOCAL_POLLING_INTERVAL",
    30,
)

# Seconds without changes (and with unchanged file sizes) before a sync is
# queued, so half-written files are not indexed.
SOURCES_LOCAL_DEBOUNCE: int = get_int_from_env("PAPERLESS_SOURCES_LOCAL_DEBOUNCE", 3)


# --- OneDrive / SharePoint adapter (Microsoft Graph), see _fork/GRAPH.md ---

# Application (client) ID and client secret of the Entra app registration.
SOURCES_ONEDRIVE_CLIENT_ID: str = os.getenv("PAPERLESS_SOURCES_ONEDRIVE_CLIENT_ID", "")
SOURCES_ONEDRIVE_CLIENT_SECRET: str = os.getenv(
    "PAPERLESS_SOURCES_ONEDRIVE_CLIENT_SECRET",
    "",
)
# "common" (personal + work accounts), "organizations", "consumers" or a
# tenant ID/domain for a single-tenant app registration.
SOURCES_ONEDRIVE_TENANT: str = os.getenv("PAPERLESS_SOURCES_ONEDRIVE_TENANT", "common")
# Request write permissions (needed for uploads, #31). Off: read-only scopes.
SOURCES_ONEDRIVE_UPLOAD: bool = get_bool_from_env(
    "PAPERLESS_SOURCES_ONEDRIVE_UPLOAD",
    "false",
)
# Public https URL of /api/sources/onedrive/webhook/ for change notifications
# (#30). Empty: no webhooks, changes are found by polling only.
SOURCES_ONEDRIVE_WEBHOOK_URL: str = os.getenv(
    "PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL",
    "",
)
# Graph client: attempts per request on 429/503/504/network errors, longest
# Retry-After the worker waits for (longer: raise Throttled and retry the
# task later), parallel Graph calls per account and process, timeout.
SOURCES_ONEDRIVE_MAX_RETRIES: int = get_int_from_env(
    "PAPERLESS_SOURCES_ONEDRIVE_MAX_RETRIES",
    5,
)
SOURCES_ONEDRIVE_MAX_RETRY_WAIT: int = get_int_from_env(
    "PAPERLESS_SOURCES_ONEDRIVE_MAX_RETRY_WAIT",
    120,
)
SOURCES_ONEDRIVE_MAX_CONCURRENCY: int = get_int_from_env(
    "PAPERLESS_SOURCES_ONEDRIVE_MAX_CONCURRENCY",
    4,
)
SOURCES_ONEDRIVE_TIMEOUT: int = get_int_from_env(
    "PAPERLESS_SOURCES_ONEDRIVE_TIMEOUT",
    60,
)


# --- Windows agent adapter, see _fork/WINDOWS_AGENT_PROTOCOL.md ---

# Seconds between application heartbeats of an agent; offline after 3 missed.
SOURCES_AGENT_HEARTBEAT_INTERVAL: int = get_int_from_env(
    "PAPERLESS_SOURCES_AGENT_HEARTBEAT_INTERVAL",
    30,
)
# Seconds to wait for the answer to list/changes/stat/upload requests.
SOURCES_AGENT_REQUEST_TIMEOUT: int = get_int_from_env(
    "PAPERLESS_SOURCES_AGENT_REQUEST_TIMEOUT",
    30,
)
# Seconds a download or upload stream may stay idle before it is aborted.
SOURCES_AGENT_STREAM_TIMEOUT: int = get_int_from_env(
    "PAPERLESS_SOURCES_AGENT_STREAM_TIMEOUT",
    60,
)
# Accept unencrypted agent connections. Development only.
SOURCES_AGENT_ALLOW_INSECURE: bool = get_bool_from_env(
    "PAPERLESS_SOURCES_AGENT_ALLOW_INSECURE",
    "false",
)
# Device tokens are replaced after this many days (0 disables rotation).
SOURCES_AGENT_TOKEN_ROTATION_DAYS: int = get_int_from_env(
    "PAPERLESS_SOURCES_AGENT_TOKEN_ROTATION_DAYS",
    30,
)
# How long a pairing code stays valid.
SOURCES_AGENT_PAIRING_CODE_MINUTES: int = get_int_from_env(
    "PAPERLESS_SOURCES_AGENT_PAIRING_CODE_MINUTES",
    10,
)
# Connection attempts per client IP and minute before the server answers 4429.
SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE: int = get_int_from_env(
    "PAPERLESS_SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE",
    30,
)


def parse_sources_beat_schedule(value: str) -> dict:
    """Celery beat entries of the sources app, merged into CELERY_BEAT_SCHEDULE."""
    if not SOURCES_ENABLED:
        return {}
    schedule: dict = {}
    if SOURCES_ONEDRIVE_WEBHOOK_URL:
        # Create missing and renew expiring OneDrive webhook subscriptions.
        schedule["Renew OneDrive webhook subscriptions"] = {
            "task": "sources_onedrive.tasks.renew_subscriptions",
            "schedule": crontab(minute="17"),
            "options": {"expires": 50 * 60.0},
        }
    if SOURCES_UPLOAD_ENABLED and SOURCES_UPLOAD_CRON.strip() != "disable":
        minute, hour, day_month, month, day_week = SOURCES_UPLOAD_CRON.split()
        schedule["Upload approved documents to sources"] = {
            "task": "sources.tasks.process_outbox",
            "schedule": crontab(minute, hour, day_week, day_month, month),
            "options": {"expires": 4.5 * 60.0},
        }
    if value.strip() == "disable":
        return schedule
    minute, hour, day_month, month, day_week = value.split()
    return schedule | {
        "Sync external sources": {
            "task": "sources.tasks.sync_all_drives",
            "schedule": crontab(minute, hour, day_week, day_month, month),
            # expire before the next default run is queued
            "options": {
                "expires": 4.5 * 60.0,
                "headers": {"trigger_source": "scheduled"},
            },
        },
    }


SOURCES_BEAT_SCHEDULE: dict = parse_sources_beat_schedule(SOURCES_SYNC_CRON)


def _zone_ocr_skip_reasons() -> list[str]:
    """Choices of upstream's ``RunZoneOcrResponse.reason`` (imported lazily)."""
    from documents.zone_ocr import ZoneOcrSkipReason

    return [reason.value for reason in ZoneOcrSkipReason]


# OpenAPI enum names of the /api/sources/ endpoints. Without them drf-spectacular
# resolves name collisions (e.g. "reason", "kind") by renaming enums, which would
# change component names of upstream endpoints. Merged into
# SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"].
SOURCES_ENUM_NAME_OVERRIDES: dict[str, str] = {
    "SourceAccountKindEnum": "sources.models.SourceAccount.Kind",
    "SourceAccountStatusEnum": "sources.models.SourceAccount.Status",
    "SourceDriveKindEnum": "sources.models.SourceDrive.Kind",
    "DocumentLocationStatusEnum": "sources.models.DocumentLocation.Status",
    "PathRuleKindEnum": "sources.models.PathRule.Kind",
    "IgnoredItemReasonEnum": "sources.models.IgnoredItem.Reason",
    "OutboxItemStatusEnum": "sources.models.OutboxItem.Status",
    # Upstream enum that shares the field name "reason"; pinned to its upstream name.
    "ReasonEnum": "paperless.settings.sources._zone_ocr_skip_reasons",
}
