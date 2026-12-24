"""Deleting files together with their documents, and bringing them back (#194).

With the mode Move-Rename-Delete the file of a document is deleted right away
when the document is deleted *on purpose*: through the API and the UI, by bulk
edit or by a workflow (:mod:`sources.on_purpose`). A document that goes to the trash
for any other reason (path rules, a removed source, a file that is gone) keeps
its file.

Every such file has one row (:class:`~sources.models.DeletedFile`) with where it
is (``place``) and what the document asks for (``wanted``). The user may change
the latter at any time by restoring the document or emptying the trash, and
:func:`run` brings both together::

    wanted      file in the source   recycle bin      trash folder    gone
    deleted     delete               (done)           (done)          (done)
    restored    (cancelled)          restore          move back       no file
    purged      delete, then purge   (stays there)    delete          (done)

Guarantees:

* Only the file that was indexed is deleted. If it was changed since, it stays.
* A row is stored before the source is asked for anything (``started``), so after
  a crash the file is looked up first.
* The row does not depend on the document: emptying the trash does not cancel a
  deletion that waits for a source.

The rows belong to the queue of their source (:func:`sources.fileops.run_drive`).
"""

from __future__ import annotations

import dataclasses
import logging
import posixpath
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from documents.models import Document
from sources import conf
from sources.adapters import Removal
from sources.adapters import RemovedFile
from sources.adapters import RemovedTo
from sources.backlog import SOURCE_DOWN
from sources.backlog import spec_from_json
from sources.backlog import spec_to_json
from sources.consumer import LocationSpec
from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import RestoreByHand
from sources.exceptions import SourceError
from sources.exceptions import UploadNotSupported
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import SourceDrive
from sources.on_purpose import keeps_files
from sources.on_purpose import on_purpose

if TYPE_CHECKING:
    import datetime
    from collections.abc import Callable
    from collections.abc import Iterable

    from django.db.models import QuerySet

    from sources.adapters import SourceAdapter
    from sources.adapters import SourceItem

logger = logging.getLogger("paperless.sources.deletion")

Status = DeletedFile.Status
Place = DeletedFile.Place
Wanted = DeletedFile.Wanted

#: Not started yet: restoring the document cancels the deletion.
PLANNED = (Status.COLLECTED, Status.CONFIRM, Status.QUEUED)

#: Suggested when the mode Move-Rename-Delete is selected.
DEFAULT_TRASH_FOLDER = "/.paperless-trash"

CHANGED = "The file was changed since it was indexed, so it was not deleted."
BY_HAND = (
    "The file is in the recycle bin of the source. Restore it there; "
    "Paperless then connects it to this document again."
)
NO_FILE = "The file was deleted for good and can't be restored."


# --------------------------------------------------------------------------
# What happens to the document (called by sources.signals)
# --------------------------------------------------------------------------


def _row(document_id: int) -> DeletedFile | None:
    return (
        DeletedFile.objects.select_for_update().filter(document_id=document_id).first()
    )


def document_deleted(document: Document) -> None:
    """``document`` was moved to the trash (inside its transaction)."""
    if document.root_document_id is not None or not conf.enabled():
        return
    with transaction.atomic():
        row = _row(document.pk)
        if row is not None and row.place != Place.SOURCE:
            # Its file was removed already, and is not (completely) back yet.
            row.wanted = Wanted.DELETED
            if row.status != Status.RUNNING:
                row.status = Status.DONE
            row.save()
            return
        if not on_purpose():
            return
        location = _present_file(document.pk)
        if location is None or not location.drive.may_delete:
            return
        _plan(document, location)
    from sources import fileops

    transaction.on_commit(fileops.request_dispatch)


def _present_file(document_id: int) -> DocumentLocation | None:
    return (
        DocumentLocation.global_objects.filter(
            document_id=document_id,
            status=DocumentLocation.Status.PRESENT,
        )
        .select_related("drive__account")
        .first()
    )


def _plan(document: Document, location: DocumentLocation) -> None:
    DeletedFile.objects.update_or_create(
        document_id=document.pk,
        defaults={
            "title": document.title[:128],
            "drive": location.drive,
            "wanted": Wanted.DELETED,
            "place": Place.SOURCE,
            "status": Status.COLLECTED,
            "file": spec_to_json(LocationSpec.of(location)),
            "path": location.path,
            "removed": None,
            "merged_into": None,
            "started": False,
            "restore_path": "",
            "error": "",
            "attempts": 0,
            "confirmed": False,
            "created": timezone.now(),
            "queued_at": None,
            "not_before": None,
            "source_down": False,
            "finished_at": None,
        },
    )


def document_merged(
    document: Document,
    location: DocumentLocation,
    removed: RemovedFile,
    merged_into: int,
) -> None:
    """The file of ``document`` was removed in favor of an identical one."""
    _plan(document, location)
    DeletedFile.objects.filter(document_id=document.pk).update(
        status=Status.DONE,
        place=removed.place,
        removed=dataclasses.asdict(removed),
        merged_into=merged_into,
        finished_at=timezone.now(),
    )


def document_restored(document: Document) -> None:
    """``document`` left the trash (inside its transaction)."""
    if document.root_document_id is not None:
        return
    with transaction.atomic():
        row = _row(document.pk)
        if row is None:
            return
        if row.place == Place.SOURCE and row.status != Status.RUNNING:
            row.delete()
            return
        row.wanted = Wanted.RESTORED
        if row.place == Place.GONE and row.merged_into is None:
            row.status = Status.FAILED
            row.error = NO_FILE
        elif row.status != Status.RUNNING:
            _queue_again(row)
        row.save()
        _kick(row)


def document_purged(document_id: int) -> None:
    """The document is deleted permanently (inside its transaction)."""
    with transaction.atomic():
        row = _row(document_id)
        if row is None:
            return
        pending = row.place == Place.SOURCE and row.status != Status.FAILED
        if not pending and row.place != Place.TRASH_FOLDER:
            row.delete()
            return
        row.wanted = Wanted.PURGED
        if row.place == Place.TRASH_FOLDER and row.status != Status.RUNNING:
            _queue_again(row)
        row.save()
        _kick(row)


def file_is_back(document_id: int) -> None:
    """The document has a file again, e.g. because the user restored it."""
    DeletedFile.objects.filter(document_id=document_id).exclude(
        place=Place.SOURCE,
    ).delete()


def _queue_again(row: DeletedFile) -> None:
    row.status = Status.QUEUED
    row.error = ""
    row.attempts = 0
    row.not_before = None
    row.source_down = False
    row.queued_at = timezone.now()


def _kick(row: DeletedFile) -> None:
    from sources import fileops

    if row.status == Status.QUEUED:
        fileops.kick(row.drive_id)


# --------------------------------------------------------------------------
# Dispatching and confirming, like sources.fileops
# --------------------------------------------------------------------------


def dispatch(counts: dict[str, int]) -> None:
    """Queue what was collected, or have the deletion of many files confirmed."""
    from sources import fileops

    collected = dict(
        DeletedFile.objects.filter(status=Status.COLLECTED).values_list(
            "pk",
            "created",
        ),
    )
    if not collected or not fileops.settled(collected.values()):
        return
    limit = conf.confirm_file_changes_above()
    if limit:
        since = timezone.now() - fileops.CHANGE_WINDOW
        before = (
            DeletedFile.objects.filter(confirmed=False)
            .filter(
                Q(status=Status.CONFIRM, created__gte=since)
                | Q(queued_at__gte=since, wanted__in=(Wanted.DELETED, Wanted.PURGED)),
            )
            .exclude(pk__in=collected)
            .count()
        )
        if len(collected) + before > limit:
            counts["confirm"] += DeletedFile.objects.filter(
                pk__in=collected,
                status=Status.COLLECTED,
            ).update(status=Status.CONFIRM)
            logger.info("%s deletions wait for a confirmation", len(collected))
            return
    counts["queued"] += _queue(list(collected))


def _queue(ids: list[int], *, confirmed: bool = False) -> int:
    from sources import fileops

    rows = DeletedFile.objects.filter(
        pk__in=ids,
        status__in=(Status.COLLECTED, Status.CONFIRM),
    )
    drive_ids = set(rows.values_list("drive_id", flat=True))
    count = rows.update(
        status=Status.QUEUED,
        confirmed=confirmed,
        queued_at=timezone.now(),
        not_before=None,
    )
    for drive_id in drive_ids:
        fileops.kick(drive_id)
    return count


def to_confirm() -> QuerySet[DeletedFile]:
    return DeletedFile.objects.filter(status=Status.CONFIRM)


def confirm(rows: QuerySet[DeletedFile]) -> int:
    return _queue(list(rows.values_list("pk", flat=True)), confirmed=True)


def reject(rows: QuerySet[DeletedFile]) -> int:
    """Keep the files. Their documents stay in the trash."""
    return rows.delete()[0]


def failed() -> QuerySet[DeletedFile]:
    """What did not work, for the admin."""
    return DeletedFile.objects.filter(status=Status.FAILED)


def retry(rows: QuerySet[DeletedFile]) -> int:
    count = 0
    with transaction.atomic():
        for row in rows.select_for_update().filter(
            status__in=(Status.FAILED, Status.QUEUED),
        ):
            _queue_again(row)
            row.confirmed = True
            row.save()
            _kick(row)
            count += 1
    return count


def dismiss(rows: QuerySet[DeletedFile]) -> int:
    """Accept that a file could not be deleted: it stays in its source."""
    return rows.filter(
        status=Status.FAILED,
        place=Place.SOURCE,
        wanted=Wanted.DELETED,
    ).delete()[0]


# --------------------------------------------------------------------------
# Working
# --------------------------------------------------------------------------


class Wait(SourceError):
    """Something else has to be finished first."""


def due(drive_id: int | None = None) -> QuerySet[DeletedFile]:
    """Queued rows, and those interrupted by a crash."""
    rows = DeletedFile.objects.filter(
        Q(not_before__isnull=True) | Q(not_before__lte=timezone.now()),
        status__in=(Status.QUEUED, Status.RUNNING),
        drive__active=True,
    )
    return rows if drive_id is None else rows.filter(drive_id=drive_id)


def next_attempt(drive_id: int) -> datetime.datetime | None:
    return (
        DeletedFile.objects.filter(
            drive_id=drive_id,
            status__in=(Status.QUEUED, Status.RUNNING),
            not_before__isnull=False,
        )
        .order_by("not_before")
        .values_list("not_before", flat=True)
        .first()
    )


def source_available(drive_id: int) -> None:
    DeletedFile.objects.filter(
        drive_id=drive_id,
        status__in=(Status.QUEUED, Status.RUNNING),
        source_down=True,
    ).update(source_down=False, not_before=None)


def has_work() -> bool:
    return DeletedFile.objects.filter(
        status__in=(Status.COLLECTED, Status.QUEUED, Status.RUNNING),
    ).exists()


def run(row_id: int) -> None:
    """Bring one file to where its document wants it.

    Only called with the lock of its source (:func:`sources.fileops.run_drive`).
    Raises :data:`~sources.backlog.SOURCE_DOWN`.
    """
    with transaction.atomic():
        row = (
            DeletedFile.objects.select_for_update(of=("self",))
            .select_related("drive__account")
            .filter(pk=row_id, status__in=(Status.QUEUED, Status.RUNNING))
            .first()
        )
        if row is None:
            return
        row.status = Status.RUNNING
        row.attempts += 1
        row.not_before = None
        row.save()
    try:
        _step(row)
    except Wait as exc:
        _again(row, str(exc))
    except (FileLocked, FileChanged) as exc:
        _again(row, str(exc))
    except (OperationRefused, UploadNotSupported, ValueError) as exc:
        logger.warning("%s refused: %s", row, exc)
        _fail(row, str(exc))
    except SOURCE_DOWN as exc:
        logger.info("%s has to wait: %s", row, exc)
        _again(row, f"{type(exc).__name__}: {exc}", source_down=True)
        raise
    except Exception as exc:  # must not stop the other files
        logger.exception("%s failed", row)
        _again(row, f"{type(exc).__name__}: {exc}")


def _step(row: DeletedFile) -> None:
    adapter = row.drive.get_adapter()
    if row.wanted == Wanted.RESTORED:
        if row.place == Place.SOURCE:
            _cancel(row, adapter)
        else:
            _restore(row, adapter)
    elif row.place == Place.SOURCE:
        _delete(row, adapter)
    elif row.wanted == Wanted.PURGED and row.place == Place.TRASH_FOLDER:
        adapter.purge(_removed(row))
        logger.info("Deleted %s for good (document %s)", row.path, row.document_id)
        _update(row, place=Place.GONE)
    else:
        _update(row)


def _removed(row: DeletedFile) -> RemovedFile:
    return RemovedFile(**(row.removed or {}))


def _update(row: DeletedFile, **changes: Any) -> None:
    """Store the result of a step, and whether there is another one."""
    with transaction.atomic():
        current = _row(row.document_id)
        if current is None:
            return
        for name, value in changes.items():
            setattr(current, name, value)
        current.error = ""
        current.finished_at = timezone.now()
        if current.wanted == Wanted.PURGED and current.place in {
            Place.GONE,
            Place.RECYCLE_BIN,
        }:
            current.delete()
            return
        settled = current.wanted == Wanted.DELETED and current.place != Place.SOURCE
        if settled:
            current.status = Status.DONE
        else:  # the document was restored or purged meanwhile
            _queue_again(current)
        current.save()


def _later(row: DeletedFile) -> datetime.datetime:
    from sources import fileops

    return fileops.next_try(row.attempts)


def _again(row: DeletedFile, error: str, *, source_down: bool = False) -> None:
    DeletedFile.objects.filter(pk=row.pk).update(
        status=Status.QUEUED,
        error=error,
        source_down=source_down,
        not_before=_later(row),
    )


def _fail(row: DeletedFile, error: str) -> None:
    """Not possible. Changes that were made meanwhile are still carried out."""
    with transaction.atomic():
        current = _row(row.document_id)
        if current is None:
            return
        if current.wanted != row.wanted:
            _queue_again(current)
        elif current.wanted == Wanted.PURGED:
            # Nobody is left who could look at it: the file stays.
            logger.warning("%s stays: %s", current.path, error)
            current.delete()
            return
        else:
            current.status = Status.FAILED
            current.error = error
        current.save()


# --- deleting ----------------------------------------------------------------


def _delete(row: DeletedFile, adapter: SourceAdapter) -> None:
    from sources.fileops import is_unchanged
    from sources.indexer import spec_item

    if not row.started and not _refresh(row):
        return
    spec = spec_from_json(row.file)
    item = spec_item(spec)
    try:
        current = adapter.stat(item)
    except ItemNotFound:
        if not row.started:
            _missing(row)
            return
        _deleted(row, adapter.find_removed(item))
        return
    if not is_unchanged(adapter, spec, current):
        raise OperationRefused(CHANGED)
    if not row.drive.may_delete:
        raise OperationRefused(
            "The mode of the source no longer allows deleting files.",
        )
    DeletedFile.objects.filter(pk=row.pk).update(started=True)
    row.started = True
    try:
        removed = adapter.delete(current, reason=Removal.DOCUMENT)
    except (OperationRefused, FileLocked, FileChanged):
        DeletedFile.objects.filter(pk=row.pk).update(started=False)
        raise
    except ItemNotFound:
        removed = adapter.find_removed(item)
    _deleted(row, removed)


def _refresh(row: DeletedFile) -> bool:
    """Take over where the file is now. Returns whether there still is one here."""
    if FileOperation.global_objects.filter(
        document_id=row.document_id,
        status=FileOperation.Status.RUNNING,
    ).exists():
        raise Wait("The file is being moved.")
    location = (
        DocumentLocation.global_objects.filter(document_id=row.document_id)
        .select_related("drive")
        .first()
    )
    if location is None:
        # The document was deleted permanently, or its file moved to paperless.
        if Document.global_objects.filter(pk=row.document_id).exists():
            DeletedFile.objects.filter(pk=row.pk).delete()
            return False
        return True
    if location.status != DocumentLocation.Status.PRESENT:
        _update(row, place=Place.GONE)  # deleted by somebody else
        return False
    moved = location.drive_id != row.drive_id
    row.file = spec_to_json(LocationSpec.of(location))
    row.path = location.path
    row.drive = location.drive
    DeletedFile.objects.filter(pk=row.pk).update(
        file=row.file,
        path=row.path,
        drive=row.drive,
    )
    if moved:  # a move to another source was finished first
        with transaction.atomic():
            current = _row(row.document_id)
            if current is not None:
                _queue_again(current)
                current.save()
                _kick(current)
        return False
    return True


def _missing(row: DeletedFile) -> None:
    """The file is not in its place, and paperless did not remove it."""
    from sources import fileops

    if DocumentLocation.global_objects.filter(document_id=row.document_id).exists():
        fileops.request_sync(row.drive_id)
        raise Wait("The file is not in its place any more.")
    _update(row, place=Place.GONE)


def _deleted(row: DeletedFile, removed: RemovedFile) -> None:
    logger.info(
        "Deleted %s with document %s (%s)",
        row.path,
        row.document_id,
        removed.place,
    )
    spec = spec_from_json(row.file)
    with transaction.atomic():
        DocumentLocation.global_objects.filter(document_id=row.document_id).update(
            status=DocumentLocation.Status.DELETED,
            gone_at=timezone.now(),
        )
        # If the user restores the file after the document was deleted
        # permanently, it is indexed as a new one.
        IgnoredItem.objects.filter(
            drive_id=row.drive_id,
            external_id=spec.external_id,
            reason=IgnoredItem.Reason.DELETED,
        ).delete()
        _update(
            row,
            place=str(removed.place),
            removed=dataclasses.asdict(removed),
            started=False,
        )


def _cancel(row: DeletedFile, adapter: SourceAdapter) -> None:
    """The document was restored while its file was being deleted."""
    from sources.indexer import spec_item

    item = spec_item(spec_from_json(row.file))
    if row.started and not adapter.exists(item):
        _deleted(row, adapter.find_removed(item))
        return
    DeletedFile.objects.filter(pk=row.pk, wanted=Wanted.RESTORED).delete()


# --- restoring ---------------------------------------------------------------


def _restore(row: DeletedFile, adapter: SourceAdapter) -> None:
    try:
        item = _bring_back(row, adapter)
    except (RestoreByHand, ItemNotFound) as exc:
        if row.merged_into is None:
            by_hand = isinstance(exc, RestoreByHand) and row.place != Place.GONE
            if not by_hand:
                DeletedFile.objects.filter(pk=row.pk).update(place=Place.GONE)
            _fail(row, BY_HAND if by_hand else NO_FILE)
            return
        try:
            item = _copy_of_identical(row, adapter)
        except (OperationRefused, UploadNotSupported, ItemNotFound) as copy_exc:
            _back_to_trash(row, str(copy_exc))
            return
    except (OperationRefused, UploadNotSupported) as exc:
        if row.merged_into is not None:
            _back_to_trash(row, str(exc))
            return
        raise
    _restored(row, item)


def _bring_back(row: DeletedFile, adapter: SourceAdapter) -> SourceItem:
    if row.place == Place.GONE:
        raise ItemNotFound(row.path)
    removed = _removed(row)
    if row.restore_path and (found := _restored_before(row, adapter)) is not None:
        return found
    return _put(row, lambda folder, name: adapter.restore(removed, folder, name))


def _put(
    row: DeletedFile,
    put: Callable[[str, str], SourceItem],
) -> SourceItem:
    """Call ``put`` with the old name, or the first free one after it."""
    from sources.targets import free_names

    folder, old_name = posixpath.split(row.path)
    for name in free_names(old_name):
        # Recorded first, so a file that is back is found after a crash.
        DeletedFile.objects.filter(pk=row.pk).update(
            restore_path=posixpath.join(folder, name),
        )
        try:
            return put(folder or "/", name)
        except NameTaken:
            continue
    raise OperationRefused("There are too many files with this name in the folder.")


def _restored_before(row: DeletedFile, adapter: SourceAdapter) -> SourceItem | None:
    """The file, if an interrupted attempt had already brought it back."""
    from documents.utils import compute_checksum

    found = adapter.stat_path(row.restore_path)
    spec = spec_from_json(row.file)
    if found is None or found.size != spec.size:
        return None
    if DocumentLocation.global_objects.filter(
        ~Q(document_id=row.document_id),
        drive_id=row.drive_id,
        external_id=found.external_id,
    ).exists():
        return None
    if spec.sha256:
        with adapter.fetch(found) as path:
            if compute_checksum(path) != spec.sha256:
                return None
    return found


def _copy_of_identical(row: DeletedFile, adapter: SourceAdapter) -> SourceItem:
    """A new copy of the file that was kept when the documents were merged."""
    from documents.utils import compute_checksum

    if row.restore_path and (found := _restored_before(row, adapter)) is not None:
        return found
    keep = Document.global_objects.filter(pk=row.merged_into).first()
    location = _present_file(row.merged_into)
    with ExitStack() as stack:
        if keep is not None and keep.filename:
            path = Path(keep.source_path)
        elif location is not None:
            origin = location.drive.get_adapter()
            path = stack.enter_context(origin.fetch(location.as_item()))
        else:
            raise ItemNotFound("The identical file is gone as well.")
        sha256 = spec_from_json(row.file).sha256
        if not path.is_file() or (sha256 and compute_checksum(path) != sha256):
            raise ItemNotFound("The identical file was changed since.")
        return _put(row, lambda folder, name: adapter.upload(folder, name, path))


def _back_to_trash(row: DeletedFile, reason: str) -> None:
    """A merged document is not restored without a file of its own."""
    from sources.tasks import trash_document

    error = f"The document can't be restored without its file: {reason}"
    with transaction.atomic():
        document = (
            Document.objects.select_for_update().filter(pk=row.document_id).first()
        )
        if document is None:  # deleted again meanwhile
            _update(row)
            return
        with keeps_files():
            document.delete()
        transaction.on_commit(lambda: trash_document.delay(row.document_id))
        DeletedFile.objects.filter(pk=row.pk, wanted=Wanted.DELETED).update(
            status=Status.FAILED,
            error=error,
        )
    logger.warning("Document %s stays in the trash: %s", row.document_id, reason)


def _restored(row: DeletedFile, item: SourceItem) -> None:
    from sources.fileops import evaluate
    from sources.fileops import store

    spec = spec_from_json(row.file)
    spec = dataclasses.replace(
        spec,
        location_id=None,
        path=item.path,
        external_id=item.external_id or spec.external_id,
        etag=item.etag or "",
        ctag=item.ctag or "",
        size=item.size if item.size is not None else spec.size,
        source_hash=item.source_hash or "",
        modified=item.modified or spec.modified,
    )
    with transaction.atomic():
        current = _row(row.document_id)
        document = Document.global_objects.filter(pk=row.document_id).first()
        if current is None:
            return  # recognized by a sync meanwhile
        current.place = Place.SOURCE
        current.file = spec_to_json(spec)
        current.path = item.path
        current.removed = None
        current.merged_into = None
        current.restore_path = ""
        if document is not None:
            old = DocumentLocation.global_objects.filter(document=document).first()
            if old is not None:
                spec = dataclasses.replace(spec, location_id=old.pk)
            store(document, spec)
        if current.wanted == Wanted.RESTORED:
            current.delete()
        else:  # deleted again while its file was coming back
            _queue_again(current)
            current.save()
    logger.info("Restored %s for document %s", item.path, row.document_id)
    evaluate(row.document_id)  # its target may have changed without a file


# --------------------------------------------------------------------------
# For the sync
# --------------------------------------------------------------------------


def expects(drive_id: int, path: str) -> bool:
    """Whether a new file at ``path`` may be one that is being restored."""
    return DeletedFile.objects.filter(
        drive_id=drive_id,
        restore_path=path,
        status__in=(Status.QUEUED, Status.RUNNING),
    ).exists()


def protects(document_id: int) -> bool:
    """Whether the file is about to come back: the document must not go to the
    trash because it is gone."""
    return DeletedFile.objects.filter(
        document_id=document_id,
        wanted=Wanted.RESTORED,
        status__in=(Status.QUEUED, Status.RUNNING),
    ).exists()


def known_in_trash(drive: SourceDrive) -> set[str]:
    """Paths in the trash folder that belong to a deleted document."""
    if getattr(drive, "pk", None) is None:
        return set()
    return set(
        DeletedFile.objects.filter(
            drive_id=drive.pk,
            place=Place.TRASH_FOLDER,
        ).values_list("removed__path", flat=True),
    )


def was_deleted(document_id: int) -> bool:
    """Whether paperless removed the file of this document."""
    return (
        DeletedFile.objects.filter(document_id=document_id)
        .exclude(place=Place.SOURCE)
        .exists()
    )


# --------------------------------------------------------------------------
# For the API
# --------------------------------------------------------------------------


def state(document_id: int) -> dict | None:
    """What the view of a document shows; ``None`` if its file is where it was."""
    row = DeletedFile.objects.filter(document_id=document_id).first()
    if row is None:
        return None
    return {
        "status": row.status,
        "place": row.place,
        "path": row.path,
        "error": row.error,
        "can_retry": row.status in {Status.FAILED, Status.QUEUED}
        and row.place != Place.GONE,
    }


#: What deleting a document does with its file.
KEEP = "keep"
OUTCOMES = [
    (KEEP, "The file stays"),
    (RemovedTo.RECYCLE_BIN.value, "Recycle bin of the source"),
    (RemovedTo.TRASH_FOLDER.value, "Paperless trash folder"),
    (RemovedTo.GONE.value, "Deleted for good"),
]


def outcome(drive: SourceDrive) -> str:
    """Where files of deleted documents go: one of :data:`OUTCOMES`."""
    if not drive.may_delete:
        return KEEP
    try:
        return RemovedTo(drive.get_adapter().removes_to).value
    except SourceError:
        return RemovedTo.GONE.value


def on_delete(document_id: int) -> str:
    """What deleting the document now does with its file."""
    location = _present_file(document_id)
    return KEEP if location is None else outcome(location.drive)


def deleted_with(document_ids: Iterable[int]) -> dict[int, str]:
    """Those of the documents that are deleted together with their file."""
    outcomes = {
        drive.pk: outcome(drive)
        for drive in SourceDrive.objects.filter(
            mode=SourceDrive.Mode.MOVE_RENAME_DELETE,
        ).select_related("account")
    }
    return {
        document_id: outcomes[drive_id]
        for document_id, drive_id in DocumentLocation.objects.filter(
            document_id__in=document_ids,
            drive_id__in=outcomes,
            status=DocumentLocation.Status.PRESENT,
        ).values_list("document_id", "drive_id")
    }


def has_indexed_files(drive: SourceDrive, folder: str) -> bool:
    return DocumentLocation.global_objects.filter(
        drive=drive,
        status=DocumentLocation.Status.PRESENT,
        path__istartswith=f"{folder}/",
    ).exists()
