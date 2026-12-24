"""Celery tasks of the sources app."""

from __future__ import annotations

import logging

from celery import shared_task

from sources import conf
from sources.exceptions import SourceError
from sources.exceptions import Throttled
from sources.models import SourceAccount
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
    _resume_removals()
    _resume_splitting()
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


# --- removal with documents (#163) --------------------------------------------

#: Seconds between two attempts while a sync still holds a drive's lock, and
#: how often that is tried before the periodic run takes over.
REMOVAL_RETRY_SECONDS = 15
REMOVAL_MAX_RETRIES = 20


def _remove(task, model: type[SourceDrive | SourceAccount], pk: int) -> str:
    from sources import removal

    result = removal.run(model, pk)
    if result == removal.CONTINUE:
        task.delay(pk)
    elif result == removal.BUSY:
        _resume_splitting()
    if result == removal.BUSY and task.request.retries < task.max_retries:
        raise task.retry(countdown=REMOVAL_RETRY_SECONDS)
    return result


@shared_task(bind=True, ignore_result=False, max_retries=REMOVAL_MAX_RETRIES)
def remove_drive(self, drive_id: int) -> str:
    """Remove a drive and the documents that exist only there."""
    return _remove(self, SourceDrive, drive_id)


@shared_task(bind=True, ignore_result=False, max_retries=REMOVAL_MAX_RETRIES)
def remove_account(self, account_id: int) -> str:
    """Remove an account, its drives and the documents that exist only there."""
    return _remove(self, SourceAccount, account_id)


def _resume_removals() -> None:
    """Continue removals that were interrupted, e.g. by a restart."""
    from sources import removal

    accounts, drives = removal.pending_removals()
    for account_id in accounts:
        remove_account.delay(account_id)
    for drive_id in drives:
        remove_drive.delay(drive_id)


# --- one file, one document (#188) --------------------------------------------


@shared_task(bind=True, ignore_result=False)
def split_documents(self) -> str:
    """Give every copy of a file its own document (once, after the update)."""
    from sources import splitting

    result = splitting.run()
    if result == splitting.CONTINUE:
        self.delay()
    elif result == splitting.DONE:
        # Everything that had to wait for it.
        sync_all_drives.delay()
    return result


@shared_task
def index_split_document(document_id: int) -> None:
    """Add a document created by ``sources.splitting`` to search and AI index."""
    from documents.models import Document
    from documents.signals.handlers import add_or_update_document_in_llm_index

    document = Document.objects.filter(pk=document_id).first()
    if document is None:
        return
    update_index([document_id])
    add_or_update_document_in_llm_index(sender=None, document=document)


def _resume_splitting() -> None:
    from sources import splitting

    if splitting.in_the_way():
        split_documents.delay()


@shared_task
def discard_document(document_id: int) -> None:
    """Permanently remove a document nobody needs (see ``sources.moves``)."""
    from documents.bulk_edit import delete
    from documents.tasks import empty_trash

    delete([document_id])  # search index, client notification
    empty_trash(doc_ids=[document_id])


# --- owner and permissions (#179) ---------------------------------------------


@shared_task
def apply_permissions(drive_ids: list[int], user_id: int) -> int:
    """Pass the permissions of the drives on to their existing documents."""
    from django.contrib.auth.models import User

    from sources import ownership

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return 0
    drives = ownership.drives_of(user).filter(
        pk__in=drive_ids,
        removal_requested_at__isnull=True,
    )
    return sum(
        ownership.apply(drive, user) for drive in drives.select_related("account")
    )


@shared_task
def update_index(document_ids: list[int]) -> None:
    """Update documents in the search index, e.g. who may view them."""
    from documents.search import get_backend

    with get_backend().batch_update() as batch:
        batch.add_or_update_ids(document_ids)
