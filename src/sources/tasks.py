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
    return result.summary()


@shared_task
def sync_all_drives() -> int:
    """Queue a sync for every active drive. Returns the number queued."""
    if not conf.enabled():
        return 0
    ids = list(SourceDrive.objects.filter(active=True).values_list("pk", flat=True))
    for drive_id in ids:
        sync_drive.delay(drive_id)
    return len(ids)
