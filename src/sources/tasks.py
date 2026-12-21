"""Celery tasks of the sources app."""

from __future__ import annotations

import logging

from celery import shared_task

from sources import conf
from sources.exceptions import SourceError
from sources.exceptions import Throttled
from sources.models import SourceDrive
from sources.sync import SyncRunner

logger = logging.getLogger("paperless.sources.tasks")


@shared_task(bind=True, ignore_result=False, max_retries=5)
def sync_drive(self, drive_id: int) -> str:
    """Sync one drive. Throttling by the source reschedules the task."""
    if not conf.enabled():
        logger.info(
            "Sources are disabled (PAPERLESS_SOURCES_ENABLED), not syncing drive %s",
            drive_id,
        )
        return "disabled"
    try:
        drive = SourceDrive.objects.select_related("account").get(
            pk=drive_id,
            active=True,
        )
    except SourceDrive.DoesNotExist:
        return f"drive {drive_id}: not found or inactive"
    try:
        result = SyncRunner(drive).run(raise_errors=True)
    except Throttled as exc:
        countdown = max(1.0, exc.retry_after or 60.0)
        logger.info("Drive %s throttled, retrying in %ss", drive_id, countdown)
        raise self.retry(exc=exc, countdown=countdown) from exc
    except SourceError as exc:  # recorded in SyncState by the runner
        return f"drive {drive_id}: error {type(exc).__name__}: {exc}"
    if result.status == "restart":
        # a full resync was requested while this run was in progress
        sync_drive.delay(drive_id)
    return result.summary()


@shared_task
def sync_all_drives() -> int:
    """Queue a sync for every active drive. Returns the number queued."""
    if not conf.enabled():
        return 0
    ids = list(SourceDrive.objects.filter(active=True).values_list("pk", flat=True))
    for drive_id in ids:
        sync_drive.delay(drive_id)
    # Picks up the backlog after a restart (and stale claims).
    feed_backlog.delay()
    return len(ids)


# --- upload outbox (#45-#48) --------------------------------------------------


@shared_task(bind=True, ignore_result=False, max_retries=5)
def upload_document(self, item_id: int) -> str:
    """Upload one approved document to its source (see ``sources.outbox``).

    Throttling and interrupted uploads that are still being checked are
    retried by the task; other source errors leave the item ``queued`` for
    the next ``process_outbox`` run.
    """
    if not conf.upload_enabled():
        return "disabled"
    from sources import outbox

    try:
        return outbox.upload(item_id)
    except Throttled as exc:
        countdown = max(1.0, exc.retry_after or 60.0)
        raise self.retry(exc=exc, countdown=countdown) from exc
    except outbox.UploadPending as exc:
        raise self.retry(exc=exc, countdown=60.0) from exc
    except SourceError as exc:
        logger.warning("Upload of outbox item %s failed, will retry: %s", item_id, exc)
        return f"error {type(exc).__name__}"


@shared_task
def process_outbox() -> dict[str, int]:
    """Periodic: approvals without signal, retries, crashed uploads."""
    if not conf.upload_enabled():
        return {}
    from sources import outbox

    return outbox.process_outbox()


@shared_task
def feed_backlog() -> int:
    """Dispatch pending files while consumption slots are free (#35)."""
    if not conf.enabled():
        return 0
    from sources import backlog

    return backlog.feed()
