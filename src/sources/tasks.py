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
    _resume_photo_search()
    # Picks up the backlog after a restart (and stale claims).
    feed_backlog.delay()
    return len(ids)


# --- file operations: uploads, moves, renames (#45-#48, #191) -----------------


@shared_task(bind=True, ignore_result=False, max_retries=5)
def run_file_operations(self, drive_id: int) -> str:
    """Carry out the queued file operations of a source (see ``sources.fileops``)."""
    if not conf.enabled():
        return "disabled"
    from sources import fileops

    try:
        result = fileops.run_drive(drive_id)
    except Throttled as exc:
        countdown = max(1.0, exc.retry_after or 60.0)
        raise self.retry(exc=exc, countdown=countdown) from exc
    except SourceError as exc:  # continues after the next sync of the source
        return f"error {type(exc).__name__}"
    if result == fileops.CONTINUE:
        self.delay(drive_id)
    return result


@shared_task
def dispatch_file_operations() -> dict[str, int]:
    """Start the operations that were collected since the last change."""
    if not conf.enabled():
        return {}
    from sources import fileops

    return fileops.dispatch()


@shared_task
def process_file_operations() -> dict[str, int]:
    """Periodic: changes without signal, retries, interrupted operations."""
    if not conf.enabled():
        return {}
    from sources import fileops

    return fileops.process()


@shared_task
def trash_document(document_id: int) -> None:
    """Search index and clients for a document that was moved to the trash."""
    from documents.plugins.helpers import DocumentsStatusManager
    from documents.search import get_backend

    with get_backend().batch_update() as batch:
        batch.remove(document_id)
    DocumentsStatusManager().send_documents_deleted([document_id])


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
    from sources.on_purpose import keeps_files

    with keeps_files():
        delete([document_id])  # search index, client notification
    empty_trash(doc_ids=[document_id])


# --- ignoring files of documents (#216) ----------------------------------------


@shared_task
def ignore_files(document_ids: list[int], reason: str = "manual") -> int:
    """Take documents out of the index and ignore their files from now on."""
    from sources import ignoring

    return ignoring.ignore(document_ids, reason=reason)


# --- photos among the indexed images (#217) ------------------------------------


@shared_task
def search_photos() -> str:
    """Continue the searches for photos. Only one of these tasks works at a time."""
    if not conf.enabled():
        return "disabled"
    from sources import photo_search

    result = photo_search.run()
    if result == photo_search.CONTINUE:
        search_photos.delay()
    return result


def _resume_photo_search() -> None:
    from sources import photo_search

    if photo_search.due().exists():
        search_photos.delay()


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


# --- rules of the storage paths (#214) -----------------------------------------


@shared_task
def assign_storage_paths(document_ids: list[int]) -> int:
    """Check documents whose storage path depends on the classifier, or many."""
    from sources.storage_assignment import check

    return len(check(document_ids))


# --- workflow triggers "Tag Assigned" and "Tag Removed" (#207) ----------------


@shared_task
def start_tag_workflows(changes: list[list]) -> None:
    """Changes made outside of an edit, e.g. by a management command.

    Each is ``[document, assigned tags, removed tags]``.
    """
    from sources.tag_triggers import TagChange
    from sources.tag_triggers import run_tag_workflows

    run_tag_workflows(
        TagChange(document_id, set(assigned), set(removed))
        for document_id, assigned, removed in changes
    )
