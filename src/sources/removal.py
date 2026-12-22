"""Removing a source together with its documents (#163).

Deleting a drive or an account only removes paperless' own records about it;
the documents stay, without an original if they exist nowhere else. On request
(``DELETE ...?delete_documents=true``) those documents go to the trash first.

* **Only documents that would lose their original** are deleted
  (:func:`exclusive_documents`): no location in a source that stays, and no
  file stored by paperless, neither for the document nor for one of its
  versions.
* **Trash, not permanent deletion.** The links to the source are gone once it
  is removed, so a restored document has no original. Adding the source again
  reconnects it by its checksum, also from the trash. For the same reason no
  file ends up on an ignore list when the trash is emptied later.
* **In the background.** The request only marks what is to be removed
  (``removal_requested_at``, inactive). :func:`run` works in batches and stops
  after :data:`TIME_BUDGET` seconds; the task then queues itself again. The
  mark is stored, so a removal interrupted by a restart is picked up by the
  next periodic run (:func:`pending_removals`).
* **Nothing slips through.** The removal holds the sync lock of its drives,
  and the final delete locks the drive rows and checks again. A consumption
  that finishes later fails on the missing drive and leaves no document.

Nothing here touches a file in a source.
"""

from __future__ import annotations

import logging
import time
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Exists
from django.db.models import OuterRef
from django.db.models import Q
from django.utils import timezone
from filelock import Timeout

from documents.models import Document
from documents.permissions import permitted_document_ids
from documents.permissions import user_is_unrestricted
from sources.models import DocumentLocation
from sources.models import SourceAccount
from sources.models import SourceDrive

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

logger = logging.getLogger("paperless.sources.removal")

#: Documents moved to the trash at once (one search index update each).
BATCH_SIZE = 100
#: Seconds one task run works before it queues itself again. Well below
#: Celery's task time limit (``PAPERLESS_WORKER_TIMEOUT``, 30 minutes).
TIME_BUDGET = 300.0

NO_STORED_FILE = Q(filename__isnull=True) | Q(filename="")

#: Results of :func:`run`.
DONE = "done"
BUSY = "busy"  # a sync holds the lock of a drive
CONTINUE = "continue"  # time budget used up, documents left


# --------------------------------------------------------------------------
# Which documents
# --------------------------------------------------------------------------


def _documents_in(drive_ids: Iterable[int]) -> QuerySet[Document]:
    """Documents (not in the trash) with a location in one of the drives."""
    return Document.objects.filter(
        root_document__isnull=True,
        pk__in=DocumentLocation.global_objects.filter(
            drive_id__in=list(drive_ids),
        ).values("document_id"),
    )


def _without_stored_file(documents: QuerySet[Document]) -> QuerySet[Document]:
    """Documents of which paperless stores no original, in any version."""
    stored_version = Document.objects.filter(
        root_document_id=OuterRef("pk"),
    ).exclude(NO_STORED_FILE)
    return documents.filter(NO_STORED_FILE).exclude(Exists(stored_version))


def exclusive_documents(drive_ids: Iterable[int]) -> QuerySet[Document]:
    """Documents that lose their original when the drives are removed.

    A file that is gone from another source does not count as a location
    there; a source that is being removed as well does not count either.
    """
    drive_ids = list(drive_ids)
    elsewhere = (
        DocumentLocation.global_objects.filter(
            document_id=OuterRef("pk"),
            drive__removal_requested_at__isnull=True,
        )
        .exclude(status=DocumentLocation.Status.DELETED)
        .exclude(drive_id__in=drive_ids)
    )
    return _without_stored_file(_documents_in(drive_ids)).exclude(Exists(elsewhere))


def may_delete_documents(user: User, drive_ids: Iterable[int]) -> bool:
    """Whether ``user`` may delete every document the removal would delete."""
    if user_is_unrestricted(user):
        return True
    if not user.has_perm("documents.delete_document"):
        return False
    return (
        not exclusive_documents(drive_ids)
        .exclude(pk__in=permitted_document_ids(user, perm="delete_document"))
        .exists()
    )


@dataclass(frozen=True)
class RemovalSummary:
    #: Deleted with the option, left without an original otherwise.
    documents_only_here: int
    #: Kept: also in another source.
    documents_elsewhere: int
    #: Kept: paperless stores the original (or a version) itself.
    documents_stored: int
    can_delete_documents: bool


def summary(drive_ids: Iterable[int], user: User) -> RemovalSummary:
    drive_ids = list(drive_ids)
    documents = _documents_in(drive_ids)
    total = documents.count()
    unstored = _without_stored_file(documents).count()
    exclusive = exclusive_documents(drive_ids).count()
    return RemovalSummary(
        documents_only_here=exclusive,
        documents_elsewhere=unstored - exclusive,
        documents_stored=total - unstored,
        can_delete_documents=may_delete_documents(user, drive_ids),
    )


# --------------------------------------------------------------------------
# Requesting
# --------------------------------------------------------------------------


def _mark_drives(drives: QuerySet[SourceDrive]) -> None:
    """Deactivate the drives, so nothing new is synced, fed or uploaded."""
    from sources.sync import request_full_resync

    marked = list(drives.filter(removal_requested_at__isnull=True))
    SourceDrive.objects.filter(pk__in=[drive.pk for drive in marked]).update(
        active=False,
        removal_requested_at=timezone.now(),
    )
    for drive in marked:
        # A sync in progress stops at its next page and frees the lock.
        request_full_resync(drive)


def request_drive_removal(drive: SourceDrive) -> None:
    """Remove ``drive`` and its documents in the background."""
    from sources.tasks import remove_drive

    with transaction.atomic():
        _mark_drives(SourceDrive.objects.filter(pk=drive.pk))
        transaction.on_commit(lambda: remove_drive.delay(drive.pk))
    logger.info(f"Removal of {drive} with its documents requested")


def request_account_removal(account: SourceAccount) -> None:
    """Remove ``account``, all its drives and their documents in the background."""
    from sources.tasks import remove_account

    with transaction.atomic():
        SourceAccount.objects.filter(
            pk=account.pk,
            removal_requested_at__isnull=True,
        ).update(removal_requested_at=timezone.now())
        _mark_drives(SourceDrive.objects.filter(account_id=account.pk))
        transaction.on_commit(lambda: remove_account.delay(account.pk))
    logger.info(f"Removal of {account} with its documents requested")


def pending_removals() -> tuple[list[int], list[int]]:
    """IDs of accounts and (other) drives whose removal is not finished."""
    accounts = SourceAccount.objects.filter(removal_requested_at__isnull=False)
    drives = SourceDrive.objects.filter(
        removal_requested_at__isnull=False,
        account__removal_requested_at__isnull=True,
    )
    return (
        list(accounts.values_list("pk", flat=True)),
        list(drives.values_list("pk", flat=True)),
    )


# --------------------------------------------------------------------------
# Working
# --------------------------------------------------------------------------


def _targets(model: type[SourceDrive | SourceAccount], pk: int):
    """The object to delete (if its removal was requested) and its drives."""
    target = model.objects.filter(pk=pk, removal_requested_at__isnull=False)
    if model is SourceDrive:
        return target, SourceDrive.objects.filter(pk=pk)
    return target, SourceDrive.objects.filter(account_id=pk)


def run(model: type[SourceDrive | SourceAccount], pk: int) -> str:
    """Work on the requested removal of a drive or account.

    Returns :data:`DONE` (also if there is nothing to do), :data:`BUSY` or
    :data:`CONTINUE`; the caller runs it again for the last two.
    """
    from sources.sync import lock_for

    deadline = time.monotonic() + TIME_BUDGET
    target, drives = _targets(model, pk)
    if not target.exists():
        return DONE
    _mark_drives(drives)
    with ExitStack() as locks:
        for drive in drives.order_by("pk"):
            lock = lock_for(drive)
            try:
                lock.acquire(timeout=0)
            except Timeout:
                return BUSY
            locks.callback(lock.release)
        while True:
            if not _trash_documents(drives, deadline):
                return CONTINUE
            if _delete(target, drives):
                return DONE
            if time.monotonic() >= deadline:
                return CONTINUE


def _drive_ids(drives: QuerySet[SourceDrive]) -> list[int]:
    return list(drives.values_list("pk", flat=True))


def _trash_documents(drives: QuerySet[SourceDrive], deadline: float) -> bool:
    """Move the documents to the trash. ``False`` if time ran out before."""
    from documents.bulk_edit import delete

    drive_ids = _drive_ids(drives)
    while True:
        batch = list(
            exclusive_documents(drive_ids)
            .order_by("pk")
            .values_list("pk", flat=True)[:BATCH_SIZE],
        )
        if not batch:
            return True
        if time.monotonic() >= deadline:
            return False
        # Upstream's bulk delete: versions, search index, client notification.
        delete(batch)
        logger.info(f"Moved {len(batch)} documents of a removed source to the trash")


def _delete(
    target: QuerySet[SourceDrive] | QuerySet[SourceAccount],
    drives: QuerySet[SourceDrive],
) -> bool:
    """Delete the records, unless a document turned up in the meantime.

    The row locks make a consumption that is about to store a location wait;
    it then fails because the drive is gone.
    """
    with transaction.atomic():
        instance = target.select_for_update().first()
        locked = [drive.pk for drive in drives.select_for_update().order_by("pk")]
        if exclusive_documents(locked).exists():
            return False
        if instance is not None:
            instance.delete()
            logger.info(f"Removed {instance}")
    return True
