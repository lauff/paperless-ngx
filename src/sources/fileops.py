"""File operations: carrying changes of documents out in their sources (#191).

A new upload goes into a source, and an indexed file is renamed or moved there,
when the storage path, its storage location or the title of its document asks
for it and the mode of the source allows it. Every document has one row
(:class:`~sources.models.FileOperation`) that holds the target that was
evaluated last. A file only moves when its target *changes*, so switching the
mode, an update or a file that is moved by hand start nothing.

::

    evaluate (after every change of a document, sources.targets)
      idle ── target changed ──> waiting ── no inbox tag ──> collected
      failed/refused <── invalid target / mode
    dispatch (a few seconds later, at the latest by the periodic run)
      collected ──> queued, or confirm if too many files are affected
    run_drive (one task per source)
      queued ──> running ──> done
        ^           └── source not reachable, file open or changed

Guarantees:

* No file is ever overwritten (adapters refuse it), and its content is not
  changed. If a name is taken, the file is called ``name (PPL-1).pdf``.
* An operation is recorded before it starts, with the path it tries. After a
  crash the file is looked up in its old and new place before anything is done.
* The sync knows about running operations: the file keeps its document, and an
  uploaded file is not indexed a second time (:func:`expects`).
* A file that was changed or moved by hand is synced first.

Not part of this module: identical files (:mod:`sources.merging`).
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import posixpath
import time
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from filelock import FileLock
from filelock import Timeout

from documents.file_handling import delete_empty_directories
from documents.media_lock import media_lock
from documents.models import Document
from documents.utils import compute_checksum
from sources import conf
from sources import merging
from sources import targets
from sources.adapters import SourceItem
from sources.adapters import normalize_path
from sources.backlog import SOURCE_DOWN
from sources.consumer import LocationSpec
from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import SourceError
from sources.exceptions import UploadNotSupported
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.models import SyncState
from sources.ownership import share_with_source
from sources.targets import NotAllowed
from sources.targets import Target
from sources.targets import TargetError
from sources.targets import Wanted

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from django.db.models import QuerySet

    from sources.adapters import SourceAdapter

logger = logging.getLogger("paperless.sources.fileops")

Status = FileOperation.Status
Kind = FileOperation.Kind
Cause = FileOperation.Cause

#: Planned operations that no worker has started yet.
PLANNED = (Status.COLLECTED, Status.CONFIRM, Status.QUEUED)

#: Seconds without a new change before collected operations start, so that a
#: change of many documents is seen as a whole, and the longest wait for that.
SETTLE_SECONDS = 5
SETTLE_MAX_SECONDS = 5 * 60

#: Changes in this time count as one, moves caused by indexing in that one.
CHANGE_WINDOW = datetime.timedelta(minutes=10)
INDEXING_WINDOW = datetime.timedelta(hours=24)

#: Seconds one task works on a source before it queues itself again.
TIME_BUDGET = 60.0

#: Pause before an operation is tried again; doubles with every attempt.
RETRY_SECONDS = 60
RETRY_MAX_SECONDS = 60 * 60

#: How long the sync doubts that a file is gone after paperless moved it.
PROTECT_WINDOW = datetime.timedelta(hours=24)

#: After this time the end of an indexing was missed (e.g. worker killed).
INDEXING_STALE = datetime.timedelta(minutes=15)

#: Results of :func:`run_drive`.
FINISHED = "finished"
CONTINUE = "continue"
BUSY = "busy"
PAUSED = "paused"


class Retry(SourceError):
    """The operation can't be carried out right now; try again later."""


class SyncFirst(Retry):
    """The file is not where or what the index says."""


class _StartOver(Exception):
    """The file was moved by hand: its target has to be evaluated again."""


# --------------------------------------------------------------------------
# Recording documents
# --------------------------------------------------------------------------


def register_upload(document: Document) -> FileOperation | None:
    """A new document was consumed whose original is stored by paperless.

    Called from the ``document_consumption_finished`` signal, inside the
    consumer's transaction. Tags, storage path and workflows are applied by
    other handlers of the signal, so it is evaluated after the commit.
    """
    if not conf.enabled() or document.root_document_id is not None:
        return None
    if DocumentLocation.global_objects.filter(document=document).exists():
        return None
    operation, _ = FileOperation.objects.get_or_create(
        document=document,
        defaults={"kind": Kind.UPLOAD},
    )
    transaction.on_commit(lambda: evaluate(document.pk))
    return operation


def file_indexed(document: Document, path: str) -> None:
    """A new file was indexed (inside the consumer's transaction).

    Its document counts as named like the file, and without a storage path: what
    matching and workflows assign now is a change, evaluated at the end.
    """
    if document.root_document_id is not None:
        return
    FileOperation.global_objects.get_or_create(
        document=document,
        defaults={
            "base_path": "",
            "base_name": targets.title_name(posixpath.splitext(Path(path).name)[0]),
            "indexing": True,
            "cause": Cause.INDEXING,
        },
    )


def indexing_finished(token: str) -> None:
    """All workflows of a newly indexed file ran (backlog row ``token``)."""
    item = PendingItem.objects.filter(
        token=token,
        status=PendingItem.Status.DONE,
        kind=PendingItem.Kind.NEW,
    ).first()
    if item is None:
        return
    operations = FileOperation.objects.filter(
        indexing=True,
        document__source_locations__drive_id=item.drive_id,
        document__source_locations__external_id=item.spec.get("external_id") or "",
    )
    _finish_indexing(operations)


def _finish_indexing(operations: QuerySet[FileOperation]) -> None:
    for pk, document_id in operations.values_list("pk", "document_id").distinct():
        FileOperation.objects.filter(pk=pk).update(indexing=False)
        evaluate(document_id, cause=Cause.INDEXING)


def without_baseline() -> QuerySet[DocumentLocation]:
    """Indexed files whose current target was never recorded."""
    return (
        DocumentLocation.objects.filter(
            Q(document__filename__isnull=True) | Q(document__filename=""),
            status=DocumentLocation.Status.PRESENT,
            document__deleted_at__isnull=True,
        )
        .exclude(
            document_id__in=FileOperation.global_objects.filter(
                base_name__isnull=False,
            ).values("document_id"),
        )
        .order_by("document_id")
    )


def record_baselines(*, budget: float = TIME_BUDGET) -> bool:
    """Record the current target of documents that were indexed before.

    So nothing moves because of the update itself, only what changes later.
    Returns whether all are done.
    """
    deadline = time.monotonic() + budget
    last = 0
    while True:
        ids = list(
            without_baseline()
            .filter(document_id__gt=last)
            .values_list("document_id", flat=True)
            .distinct()[:500],
        )
        if not ids:
            return True
        for document_id in ids:
            if time.monotonic() >= deadline:
                return False
            FileOperation.global_objects.get_or_create(document_id=document_id)
            evaluate(document_id)
        last = ids[-1]


# --------------------------------------------------------------------------
# Evaluating
# --------------------------------------------------------------------------


def document_changed(document_id: int) -> None:
    """For upstream's file mover: a change may affect the target of the file."""
    if not conf.enabled():
        return
    try:
        evaluate(document_id)
    except Exception:  # never fail the change itself
        logger.exception("Could not evaluate the file of document %s", document_id)


def is_released(document: Document) -> bool:
    """A document with an inbox tag waits (workflows can remove the tag too)."""
    return not document.tags.filter(is_inbox_tag=True).exists()


def location_of(document: Document) -> DocumentLocation | None:
    """The file of ``document`` in a source, also if it is in the trash."""
    return (
        DocumentLocation.global_objects.filter(
            document_id=document.pk,
            status=DocumentLocation.Status.PRESENT,
        )
        .select_related("drive", "drive__account")
        .first()
    )


def evaluate(
    document_id: int,
    *,
    cause: str = Cause.CHANGE,
    again: bool = False,
) -> str | None:
    """Compare what the document asks for with what was evaluated last.

    Plans, changes or cancels the operation accordingly; carries out nothing.
    ``again``: try an operation again that failed or was not allowed.
    Returns the new status.
    """
    with transaction.atomic():
        operation = (
            # of=("self",): ``drive`` is nullable, and PostgreSQL refuses
            # FOR UPDATE on the nullable side of an outer join (#153)
            FileOperation.objects.select_for_update(of=("self",))
            .filter(document_id=document_id)
            .select_related("document__storage_path", "drive")
            .first()
        )
        if operation is None:
            return None
        if operation.indexing or operation.status == Status.RUNNING:
            return operation.status  # evaluated at the end
        document = operation.document
        location = None if document.filename else location_of(document)
        if document.deleted_at is not None:
            return operation.status
        if document.filename or location is not None:
            if again:
                _forget_result(operation)
            _evaluate(operation, document, location, cause)
        elif operation.status in {*PLANNED, Status.WAITING}:
            operation.status = Status.IDLE  # the file is gone
        operation.save()
        if operation.status == Status.COLLECTED:
            transaction.on_commit(request_dispatch)
        return operation.status


def _forget_result(operation: FileOperation) -> None:
    operation.attempts = 0
    operation.not_before = None
    operation.source_down = False
    if operation.status == Status.REFUSED:
        # Both differ from anything a document can ask for.
        operation.base_path = None if operation.kind == Kind.UPLOAD else ""
        operation.base_name = None if operation.kind == Kind.UPLOAD else ""


def _settle(
    operation: FileOperation,
    wish: Wanted,
    status: str,
    error: str = "",
) -> None:
    """The target counts as evaluated; nothing (more) to do for it."""
    operation.base_path = wish.path
    operation.base_name = wish.name
    operation.status = status
    operation.error = error
    operation.not_before = None
    operation.source_down = False


def _changed(
    operation: FileOperation,
    location: DocumentLocation | None,
    wish: Wanted,
) -> bool:
    if location is None:  # stored by paperless
        return bool(wish.path) and wish.path != operation.base_path
    if operation.base_name is None:
        return False  # indexed before: the current state counts as evaluated
    if wish.path:
        return wish.path != operation.base_path
    return wish.name != operation.base_name


def _evaluate(
    operation: FileOperation,
    document: Document,
    location: DocumentLocation | None,
    cause: str,
) -> None:
    last_kind = operation.kind
    operation.kind = Kind.MOVE if location is not None else Kind.UPLOAD
    try:
        wish = targets.wanted(document, new_upload=operation.base_name is None)
    except TargetError as exc:
        if location is not None and operation.base_name is None:
            _settle(operation, _unrendered(document), Status.IDLE)
        elif location is None or location.drive.may_move:
            _fail(operation, str(exc))
        return
    if not _changed(operation, location, wish):
        keep = operation.status in {Status.DONE, Status.REFUSED}
        if keep:
            operation.kind = last_kind  # what it says about the last one
        _settle(
            operation,
            wish,
            operation.status if keep else Status.IDLE,
            operation.error if keep else "",
        )
        return
    operation.wanted_path = wish.path
    operation.wanted_name = wish.name
    try:
        target = (
            targets.move_target(document, location, wish)
            if location is not None
            else targets.upload_target(document, wish)
        )
    except NotAllowed as exc:
        _settle(operation, wish, Status.REFUSED, str(exc))
        return
    except TargetError as exc:
        _fail(operation, str(exc))
        return
    if location is not None and targets.is_at(location.path, target):
        _settle(operation, wish, Status.IDLE)
        return
    _plan(operation, target, location, cause, released=is_released(document))


def _unrendered(document: Document) -> Wanted:
    return Wanted("", targets.title_name(document.title))


def _fail(operation: FileOperation, error: str) -> None:
    """The target is invalid. It is not settled, so it is evaluated again."""
    operation.status = Status.FAILED
    operation.error = error
    operation.attempts = 0
    operation.drive = None
    operation.folder = ""
    operation.file_name = ""


def _plan(
    operation: FileOperation,
    target: Target,
    location: DocumentLocation | None,
    cause: str,
    *,
    released: bool,
) -> None:
    same = (operation.drive_id, operation.folder, operation.file_name) == (
        target.drive.pk,
        target.folder,
        target.name,
    )
    if same and operation.status == Status.FAILED and operation.attempts:
        return  # the source refused exactly this; only a retry helps
    if not same or operation.status not in PLANNED:
        operation.attempts = 0
        operation.not_before = None
        operation.source_down = False
        operation.path = ""
        operation.external_id = ""
        operation.merged_into = None
        operation.finished_at = None
    operation.drive = target.drive
    operation.folder = target.folder
    operation.file_name = target.name
    operation.old_path = location.path if location is not None else ""
    if not released:
        operation.status = Status.WAITING
        operation.error = ""
        operation.confirmed = False
        return
    if operation.status in {Status.CONFIRM, Status.QUEUED}:
        return
    if operation.status != Status.COLLECTED:
        operation.cause = cause
        operation.confirmed = False
        operation.collected_at = timezone.now()
    operation.status = Status.COLLECTED
    operation.error = ""


def retry(operation: FileOperation) -> str | None:
    """Try again now, e.g. after the mode of the source was changed."""
    status = evaluate(operation.document_id, again=True)
    if status == Status.QUEUED:
        kick(operation.drive_id)
    return status


# --------------------------------------------------------------------------
# Dispatching and confirming
# --------------------------------------------------------------------------


def _lock(name: str) -> FileLock:
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / f"{name}.lock"))


def request_dispatch() -> None:
    """Start the collected operations soon; many requests lead to one task."""
    from sources.tasks import dispatch_file_operations

    if cache.add("sources-fileops-dispatch", 1, timeout=SETTLE_SECONDS):
        dispatch_file_operations.apply_async(countdown=SETTLE_SECONDS + 1)


def dispatch() -> dict[str, int]:
    """Queue the collected operations, or have a large change confirmed."""
    from sources import splitting

    if splitting.in_the_way():
        return {}
    lock = _lock("fileops-dispatch")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return {}
    try:
        counts = {"queued": 0, "confirm": 0}
        _dispatch_changes(counts)
        _dispatch_indexed(counts)
        return counts
    finally:
        lock.release()


def _dispatch_changes(counts: dict[str, int]) -> None:
    collected = FileOperation.objects.filter(
        status=Status.COLLECTED,
        cause=Cause.CHANGE,
    )
    times = list(collected.values_list("collected_at", flat=True))
    if not times:
        return
    now = timezone.now()
    if max(times) > now - datetime.timedelta(seconds=SETTLE_SECONDS) and min(
        times,
    ) > now - datetime.timedelta(seconds=SETTLE_MAX_SECONDS):
        request_dispatch()  # more may follow
        return
    others = FileOperation.objects.filter(cause=Cause.CHANGE)
    _queue_or_confirm(collected, others, CHANGE_WINDOW, counts)


def _dispatch_indexed(counts: dict[str, int]) -> None:
    collected = FileOperation.objects.filter(
        status=Status.COLLECTED,
        cause=Cause.INDEXING,
    )
    drive_ids = collected.order_by().values_list("drive_id", flat=True).distinct()
    for drive_id in list(drive_ids):
        if _still_indexing(drive_id):
            continue
        others = FileOperation.objects.filter(
            cause=Cause.INDEXING,
            drive_id=drive_id,
        )
        _queue_or_confirm(
            collected.filter(drive_id=drive_id),
            others,
            INDEXING_WINDOW,
            counts,
        )


def _still_indexing(drive_id: int) -> bool:
    """Whether more files of the source may follow: it was never listed
    completely, a sync is running, or its backlog is not empty."""
    state = SyncState.objects.filter(drive_id=drive_id).first()
    if state is not None and (
        state.last_success is None
        or (state.last_run is not None and state.last_run > state.last_success)
    ):
        return True
    return (
        PendingItem.objects.filter(
            drive_id=drive_id,
            status__in=(PendingItem.Status.PENDING, PendingItem.Status.PROCESSING),
        ).exists()
        or FileOperation.objects.filter(
            indexing=True,
            document__source_locations__drive_id=drive_id,
        ).exists()
    )


def _queue_or_confirm(
    collected: QuerySet[FileOperation],
    others: QuerySet[FileOperation],
    window: datetime.timedelta,
    counts: dict[str, int],
) -> None:
    """``others``: operations of the same cause. Those started or held back
    shortly before count too, so a large change can't pass in small groups."""
    ids = list(collected.values_list("pk", flat=True))
    limit = conf.confirm_file_changes_above()
    if limit:
        since = timezone.now() - window
        before = (
            others.filter(confirmed=False)
            .filter(
                Q(status=Status.CONFIRM, collected_at__gte=since)
                | Q(queued_at__gte=since),
            )
            .exclude(pk__in=ids)
            .count()
        )
        if len(ids) + before > limit:
            counts["confirm"] += collected.filter(pk__in=ids).update(
                status=Status.CONFIRM,
            )
            logger.info("%s file operations wait for a confirmation", len(ids))
            return
    counts["queued"] += _queue(ids)


def _queue(ids: list[int], *, confirmed: bool = False) -> int:
    count = FileOperation.objects.filter(
        pk__in=ids,
        status__in=(Status.COLLECTED, Status.CONFIRM),
    ).update(
        status=Status.QUEUED,
        confirmed=confirmed,
        queued_at=timezone.now(),
        not_before=None,
    )
    drive_ids = (
        FileOperation.objects.filter(pk__in=ids, status=Status.QUEUED)
        .order_by()
        .values_list("drive_id", flat=True)
        .distinct()
    )
    for drive_id in list(drive_ids):
        kick(drive_id)
    return count


def to_confirm() -> QuerySet[FileOperation]:
    """What an admin can confirm or reject: large changes, and what was
    collected so far while a source is being indexed."""
    return FileOperation.objects.filter(
        Q(status=Status.CONFIRM) | Q(status=Status.COLLECTED, cause=Cause.INDEXING),
    )


def plans(
    operations: Iterable[FileOperation],
) -> list[tuple[int, int, str, str]]:
    """Document, drive, target folder and SHA-256 of planned moves
    (:func:`sources.merging.expected_twins`); renames can't end in a merge."""
    moves = [
        operation
        for operation in operations
        if operation.kind == Kind.MOVE
        and operation.drive_id is not None
        and posixpath.dirname(operation.old_path) != operation.folder
    ]
    hashes = dict(
        DocumentLocation.objects.filter(
            document_id__in=[operation.document_id for operation in moves],
        ).values_list("document_id", "sha256"),
    )
    return [
        (
            operation.document_id,
            operation.drive_id,
            operation.folder,
            hashes.get(operation.document_id, ""),
        )
        for operation in moves
    ]


def confirm(operations: QuerySet[FileOperation]) -> int:
    with transaction.atomic():
        ids = list(operations.values_list("pk", flat=True))
        return _queue(ids, confirmed=True)


def reject(operations: QuerySet[FileOperation]) -> int:
    """Leave the files where they are until their target changes again."""
    count = 0
    with transaction.atomic():
        for operation in operations.select_for_update(of=("self",)):
            wish = Wanted(operation.wanted_path, operation.wanted_name)
            _settle(operation, wish, Status.IDLE)
            operation.save()
            count += 1
    return count


def kick(drive_id: int | None, *, countdown: int = 0) -> None:
    """Start working on the queued operations of a source."""
    from sources.tasks import run_file_operations

    if drive_id is None:
        return
    if countdown and not cache.add(
        f"sources-fileops-wakeup-{drive_id}",
        1,
        timeout=max(1, countdown - 1),
    ):
        return
    transaction.on_commit(
        lambda: run_file_operations.apply_async(
            args=(drive_id,),
            countdown=countdown or None,
        ),
    )


def source_available(drive: SourceDrive) -> None:
    """``drive`` was synced: continue what waited for it, and start what was
    collected while it was indexed."""
    FileOperation.objects.filter(
        drive=drive,
        status__in=(Status.QUEUED, Status.RUNNING),
        source_down=True,
    ).update(source_down=False, not_before=None)
    if _due(drive.pk).exists():
        kick(drive.pk)
    if FileOperation.objects.filter(status=Status.COLLECTED, drive=drive).exists():
        request_dispatch()


def has_work() -> bool:
    """Whether :func:`process` may have something to do after a restart."""
    return (
        FileOperation.global_objects.filter(
            Q(indexing=True)
            | Q(status__in=(Status.COLLECTED, Status.QUEUED, Status.RUNNING)),
        ).exists()
        or without_baseline().exists()
    )


def process() -> dict[str, int]:
    """Periodic run: changes without a signal, retries, crashed operations."""
    record_baselines()
    _finish_indexing(
        FileOperation.objects.filter(
            indexing=True,
            created__lt=timezone.now() - INDEXING_STALE,
        ),
    )
    # The inbox tag is gone, or an invalid target may have become valid.
    recheck = FileOperation.objects.filter(
        (Q(status=Status.WAITING) & ~Q(document__tags__is_inbox_tag=True))
        | Q(status=Status.FAILED, attempts=0),
    )
    # The source was removed.
    FileOperation.objects.filter(
        status=Status.RUNNING,
        drive__isnull=True,
    ).update(status=Status.QUEUED)
    lost = FileOperation.objects.filter(status__in=PLANNED, drive__isnull=True)
    for document_id in {
        *recheck.values_list("document_id", flat=True),
        *lost.values_list("document_id", flat=True),
    }:
        evaluate(document_id)
    counts = dispatch()
    for drive_id in _due().order_by().values_list("drive_id", flat=True).distinct():
        kick(drive_id)
    return counts


# --------------------------------------------------------------------------
# Working
# --------------------------------------------------------------------------


def _due(drive_id: int | None = None) -> QuerySet[FileOperation]:
    """Queued operations, and those interrupted by a crash."""
    operations = FileOperation.global_objects.filter(
        # A document in the trash waits, but a started operation is finished.
        Q(status=Status.QUEUED, deleted_at__isnull=True) | Q(status=Status.RUNNING),
        Q(not_before__isnull=True) | Q(not_before__lte=timezone.now()),
        drive__isnull=False,
        drive__active=True,
    )
    return operations if drive_id is None else operations.filter(drive_id=drive_id)


def run_drive(drive_id: int, *, budget: float = TIME_BUDGET) -> str:
    """Carry out the due operations of a source, one after the other.

    Raises one of :data:`~sources.backlog.SOURCE_DOWN` if the source can't be
    reached; the remaining operations then wait for its next sync.
    """
    from sources import splitting

    if splitting.in_the_way():
        return PAUSED
    lock = _lock(f"fileops-{drive_id}")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return BUSY
    try:
        return _run_locked(drive_id, time.monotonic() + budget)
    finally:
        lock.release()


def _run_locked(drive_id: int, deadline: float) -> str:
    seen: set[int] = set()
    while True:
        operation_id = (
            _due(drive_id)
            .exclude(pk__in=seen)
            .order_by("queued_at", "pk")
            .values_list("pk", flat=True)
            .first()
        )
        if operation_id is None:
            break
        if time.monotonic() >= deadline:
            return CONTINUE
        seen.add(operation_id)
        try:
            _run(operation_id, drive_id)
        except SOURCE_DOWN:
            FileOperation.objects.filter(
                drive_id=drive_id,
                status=Status.QUEUED,
            ).update(source_down=True, not_before=_later(1))
            raise
    if _due(drive_id).exists():
        return CONTINUE  # queued while the last one was running
    _schedule_retries(drive_id)
    return FINISHED


def _schedule_retries(drive_id: int) -> None:
    following = (
        FileOperation.objects.filter(
            drive_id=drive_id,
            status__in=(Status.QUEUED, Status.RUNNING),
            not_before__isnull=False,
        )
        .order_by("not_before")
        .values_list("not_before", flat=True)
        .first()
    )
    if following is not None:
        seconds = (following - timezone.now()).total_seconds()
        kick(drive_id, countdown=max(1, int(seconds) + 1))


def _later(attempts: int) -> datetime.datetime:
    seconds = min(RETRY_SECONDS * 2 ** max(0, attempts - 1), RETRY_MAX_SECONDS)
    return timezone.now() + datetime.timedelta(seconds=seconds)


@dataclasses.dataclass
class _Job:
    """A running operation with everything it needs."""

    operation: FileOperation
    document: Document
    target: Target
    adapter: SourceAdapter
    location: DocumentLocation | None

    def trying(self, path: str) -> None:
        """Record the next step before it is done."""
        self.operation.path = path
        self.operation.save(update_fields=["path", "modified"])


def _start(operation_id: int, drive_id: int) -> _Job | None:
    """Mark a queued operation as running, if it is still wanted."""
    operation = FileOperation.objects.filter(pk=operation_id).first()
    if operation is None:
        return None
    # Target, inbox tag and mode as they are now
    evaluate(operation.document_id)
    with transaction.atomic():
        operation = (
            FileOperation.objects.select_for_update(of=("self",))
            .select_related("drive__account", "document__storage_path")
            .filter(pk=operation_id, status=Status.QUEUED)
            .first()
        )
        if operation is None:
            return None
        if operation.drive_id != drive_id:
            kick(operation.drive_id)
            return None
        document = operation.document
        operation.status = Status.RUNNING
        operation.attempts += 1
        operation.not_before = None
        operation.save()
    return _job(operation, document)


def _job(operation: FileOperation, document: Document) -> _Job:
    drive = operation.drive
    return _Job(
        operation=operation,
        document=document,
        target=Target(drive, operation.folder, operation.file_name),
        adapter=drive.get_adapter(),
        location=None if document.filename else location_of(document),
    )


def _run(operation_id: int, drive_id: int) -> None:
    """One operation, including the cleanup after a crash."""
    operation = (
        FileOperation.global_objects.select_related("drive__account")
        .filter(pk=operation_id)
        .first()
    )
    if operation is None:
        return
    document = Document.global_objects.select_related("storage_path").get(
        pk=operation.document_id,
    )
    recovering = operation.status == Status.RUNNING
    try:
        if recovering:
            job = _job(operation, document)
            if _recover(job):
                evaluate(document.pk)  # changes since it was started
                return
            _set(operation, Status.QUEUED)
            recovering = False
        for _attempt in range(3):
            job = _start(operation_id, drive_id)
            if job is None:
                return
            operation = job.operation
            try:
                if job.location is not None:
                    _move(job)
                else:
                    _upload(job)
            except _StartOver:
                _set(operation, Status.QUEUED)
            else:
                break
    except (SyncFirst, merging.NotIndexedYet) as exc:
        _again(operation, str(exc), recovering=recovering)
        _request_sync(drive_id)
    except (Retry, FileLocked, FileChanged) as exc:
        _again(operation, str(exc), recovering=recovering)
    except (OperationRefused, UploadNotSupported, ValueError) as exc:
        logger.warning("%s refused: %s", operation, exc)
        _set(operation, Status.FAILED, str(exc))
    except SOURCE_DOWN as exc:
        logger.info("%s has to wait: %s", operation, exc)
        _again(
            operation,
            f"{type(exc).__name__}: {exc}",
            recovering=recovering,
            source_down=True,
        )
        raise
    except Exception as exc:
        # A bug or a full disk must not stop the other files.
        logger.exception("%s failed", operation)
        _again(operation, f"{type(exc).__name__}: {exc}", recovering=recovering)
    else:
        evaluate(document.pk)  # changes since it was started


def _set(operation: FileOperation, status: str, error: str = "") -> None:
    operation.status = status
    operation.error = error
    operation.save(update_fields=["status", "error", "modified"])


def _again(
    operation: FileOperation,
    error: str,
    *,
    recovering: bool = False,
    source_down: bool = False,
) -> None:
    """Keep the operation and try it again later.

    It stays ``running`` if what was done so far has to be looked up first
    (:func:`_recover`): an upload that is in the source already, or a merge.
    """
    operation.refresh_from_db()
    if operation.status not in {Status.RUNNING, Status.QUEUED}:
        return
    if not recovering and not operation.external_id and operation.merged_into is None:
        operation.status = Status.QUEUED
    operation.error = error
    operation.source_down = source_down
    operation.not_before = _later(operation.attempts)
    operation.save(
        update_fields=["status", "error", "source_down", "not_before", "modified"],
    )


def _request_sync(drive_id: int) -> None:
    from sources.tasks import sync_drive

    transaction.on_commit(lambda: sync_drive.delay(drive_id))


def _done(
    job: _Job,
    spec: LocationSpec,
    *,
    extra: Callable[[], None] | None = None,
) -> None:
    """The file is at its new place: location and operation together."""
    operation = job.operation
    with transaction.atomic():
        location = _store(job.document, spec)
        operation.external_id = location.external_id
        operation.path = location.path
        operation.finished_at = timezone.now()
        _settle(
            operation,
            Wanted(operation.wanted_path, operation.wanted_name),
            Status.DONE,
        )
        operation.save()
        if extra is not None:
            extra()


def _store(document: Document, spec: LocationSpec) -> DocumentLocation:
    """``store_location`` that leaves a document in the trash there."""
    current = Document.global_objects.select_for_update().get(pk=document.pk)
    document.deleted_at = None
    location = store_location(document, spec)
    if current.deleted_at is not None:
        location.deleted_at = current.deleted_at
        location.transaction_id = current.transaction_id
        location.save(update_fields=["deleted_at", "transaction_id"])
    return location


def _place(job: _Job, put: Callable[[str], SourceItem], taken: set[str]) -> SourceItem:
    """Call ``put`` with the first free name; it raises ``NameTaken``."""
    for name in targets.free_names(job.target.name):
        if name.casefold() in taken:
            continue
        job.trying(posixpath.join(job.target.folder, name))
        try:
            return put(name)
        except NameTaken:
            continue
    raise OperationRefused("There are too many files with this name in the folder.")


def _names(items: Iterable[SourceItem]) -> set[str]:
    return {item.name.casefold() for item in items}


# --- moving within a source -------------------------------------------------


def _move(job: _Job) -> None:
    location = job.location
    item = _current_file(job, location)
    if item is None:
        return  # an earlier attempt had already moved it
    if item.path != location.path:
        # Moved by hand since the last sync: decide again from there.
        store_location(job.document, _moved_spec(location, item))
        raise _StartOver
    folder, adapter = job.target.folder, job.adapter
    taken: set[str] = set()
    if folder != item.parent:
        neighbors = adapter.list_folder(folder)
        twin = merging.find_twin(
            job.document,
            item,
            location.sha256,
            neighbors,
            adapter,
        )
        if twin is not None:
            _merge(job, twin, item)
            return
        taken = _names(neighbors)
    try:
        moved = _place(job, lambda name: adapter.move(item, folder, name), taken)
    except (FileChanged, ItemNotFound) as exc:
        raise SyncFirst("The file was changed in the source.") from exc
    _done(job, _moved_spec(location, moved))


def _moved_spec(location: DocumentLocation, item: SourceItem) -> LocationSpec:
    """The location at the place of ``item``; the content is the same."""
    return dataclasses.replace(
        LocationSpec.of(location),
        location_id=location.pk,
        path=item.path,
        external_id=item.external_id or location.external_id,
        etag=item.etag or "",
        ctag=item.ctag or location.ctag,
        size=item.size if item.size is not None else location.size,
        source_hash=item.source_hash or location.source_hash,
        modified=item.modified or location.modified,
    )


def _current_file(job: _Job, location: DocumentLocation) -> SourceItem | None:
    """The file as it is in the source now.

    ``None`` if an earlier attempt moved it and could not record that any more.
    Raises :class:`SyncFirst` if it is not the file the index knows.
    """
    adapter, known = job.adapter, location.as_item()
    try:
        item = adapter.stat(known)
    except ItemNotFound:
        item = adapter.stat_path(job.operation.path) if job.operation.path else None
        if item is None or not _is_unchanged(adapter, location, item):
            raise SyncFirst("The file is not in its place any more.") from None
        # The ID is that of the file, also if the source can't tell (inode).
        item = dataclasses.replace(item, external_id=location.external_id)
        _done(job, _moved_spec(location, item))
        return None
    if not _is_unchanged(adapter, location, item):
        raise SyncFirst("The file was changed in the source.")
    if item.path != location.path and item.path == job.operation.path:
        _done(job, _moved_spec(location, item))
        return None
    return item


def _is_unchanged(
    adapter: SourceAdapter,
    location: DocumentLocation,
    item: SourceItem,
) -> bool:
    from sources.indexer import IndexingHandler

    if not IndexingHandler.content_changed(location, item):
        return True
    if (
        item.size != location.size
        or not location.sha256
        or item.sha256
        or (item.source_hash and location.source_hash)
    ):
        return False
    # Only the time differs, or the source gives no comparable hash.
    with adapter.fetch(item) as path:
        return compute_checksum(path) == location.sha256


# --- identical files --------------------------------------------------------


def _merge(job: _Job, twin: merging.Twin, item: SourceItem | None) -> None:
    """The folder has the same file already: keep only that one.

    ``item`` is the file to remove, ``None`` for an upload (its document keeps
    the original that paperless stores, like every document in the trash).
    """
    operation = job.operation
    operation.merged_into = twin.document_id
    operation.path = twin.path
    operation.save(update_fields=["merged_into", "path", "modified"])
    if item is not None:
        try:
            job.adapter.delete(item)
        except ItemNotFound:
            pass
        except FileChanged as exc:
            raise SyncFirst("The file was changed in the source.") from exc
    _finish_merge(job)


def _finish_merge(job: _Job) -> None:
    operation = job.operation
    with transaction.atomic():
        keep = Document.objects.select_for_update().get(pk=operation.merged_into)
        merging.merge_documents(keep, job.document)
        rebase(keep.pk)
        operation.finished_at = timezone.now()
        _settle(
            operation,
            Wanted(operation.wanted_path, operation.wanted_name),
            Status.DONE,
        )
        operation.save()
        merging.discard(job.document)
    logger.info(
        "Document %s was merged into %s: %s is the same file",
        job.document.pk,
        operation.merged_into,
        operation.path,
    )


def rebase(document_id: int) -> None:
    """Take the current target as evaluated, without moving the file."""
    operation = (
        FileOperation.objects.select_for_update(of=("self",))
        .select_related("document__storage_path")
        .filter(document_id=document_id)
        .first()
    )
    if operation is None or operation.base_name is None:
        return
    if operation.status in {*PLANNED, Status.WAITING, Status.RUNNING}:
        return  # has a target of its own already
    try:
        wish = targets.wanted(operation.document)
    except TargetError:
        return
    operation.base_path = wish.path
    operation.base_name = wish.name
    operation.save(update_fields=["base_path", "base_name", "modified"])


# --- after a crash ----------------------------------------------------------


def _recover(job: _Job) -> bool:
    """An operation was interrupted after it started. Returns whether it is
    finished now; otherwise it can start from the beginning."""
    operation = job.operation
    if operation.merged_into is not None:
        if _twin_is_there(job):
            _finish_merge(job)
            return True
        # The old file may be gone as well then; the sync will tell.
        operation.merged_into = None
        operation.save(update_fields=["merged_into", "modified"])
        return False
    if job.location is not None:
        if not operation.path:
            return False
        try:
            return _current_file(job, job.location) is None
        except SyncFirst:
            return False  # found again by the next attempt
    if operation.kind != Kind.UPLOAD or not job.document.filename:
        return False
    return _recover_upload(job)


def _twin_is_there(job: _Job) -> bool:
    """The own file was, or is about to be, removed in favor of another one."""
    operation = job.operation
    twin = Document.objects.filter(pk=operation.merged_into).first()
    location = location_of(twin) if twin is not None else None
    if location is None or location.path != operation.path:
        return False
    try:
        item = job.adapter.stat(location.as_item())
    except ItemNotFound:
        return False
    if not _is_unchanged(job.adapter, location, item):
        return False
    if job.location is not None:
        try:
            own = job.adapter.stat(job.location.as_item())
            if not _is_unchanged(job.adapter, job.location, own):
                return False
            job.adapter.delete(own)
        except ItemNotFound:
            pass
    return True


# --- uploading --------------------------------------------------------------


def _upload(job: _Job) -> None:
    document, adapter, folder = job.document, job.adapter, job.target.folder
    if not document.filename:  # defensive: never guess
        raise OperationRefused("The document has no stored original to upload.")
    source = Path(document.source_path)
    sha256 = compute_checksum(source)
    taken: set[str] = set()
    if adapter.capabilities.move:
        own = SourceItem(external_id="", path="", size=source.stat().st_size)
        neighbors = adapter.list_folder(folder)
        same_name = next(
            (item for item in neighbors if item.path == job.target.path),
            None,
        )
        if same_name is not None and _is_lost_upload(job, same_name, sha256):
            _switch_over(job, same_name, sha256)
            return
        twin = merging.find_twin(document, own, sha256, neighbors, adapter)
        if twin is not None:
            _merge(job, twin, None)
            return
        taken = _names(neighbors)
    uploaded = _place(job, lambda name: adapter.upload(folder, name, source), taken)
    logger.info("Uploaded document %s to %s", document.pk, uploaded.path)
    # Recorded at once, so a crash from here on can't lead to a second upload.
    job.operation.external_id = uploaded.external_id
    job.operation.path = uploaded.path
    job.operation.save(update_fields=["external_id", "path", "modified"])
    _switch_over(job, uploaded, sha256)


def _is_lost_upload(job: _Job, item: SourceItem, sha256: str) -> bool:
    """The file with exactly the wanted name has the same content and no
    document: an upload whose answer got lost, or as good as one."""
    drive = job.target.drive
    known = DocumentLocation.global_objects.filter(drive=drive).filter(
        Q(external_id=item.external_id) | Q(path=item.path),
    )
    if known.exists() or item.size != Path(job.document.source_path).stat().st_size:
        return False
    if PendingItem.objects.filter(
        drive=drive,
        path=item.path,
        status=PendingItem.Status.PROCESSING,
    ).exists():
        raise Retry("The file at the target is being indexed.")
    with job.adapter.fetch(item) as path:
        return compute_checksum(path) == sha256


def _switch_over(job: _Job, uploaded: SourceItem, sha256: str) -> None:
    """Let the document use the new file instead of paperless' own copy.

    The location and the end of the stored copy are recorded together: a
    document never has both. The stored file is removed afterwards.
    """
    document, drive = job.document, job.target.drive
    stored = Path(document.source_path) if document.filename else None
    spec = LocationSpec(
        drive_id=drive.pk,
        path=uploaded.path,
        external_id=uploaded.external_id,
        etag=uploaded.etag or "",
        ctag=uploaded.ctag or "",
        size=uploaded.size,
        source_hash=uploaded.source_hash or "",
        modified=uploaded.modified,
        sha256=sha256,
    )

    def switch() -> None:
        share_with_source(document, drive.pk)
        Document.global_objects.filter(pk=document.pk).update(filename=None)
        if stored is not None:
            transaction.on_commit(lambda: _remove_stored_copy(stored))

    _done(job, spec, extra=switch)
    document.filename = None


def _remove_stored_copy(path: Path) -> None:
    """Delete paperless' own copy in ORIGINALS_DIR (never a source file)."""
    originals = Path(settings.ORIGINALS_DIR).resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(originals) or resolved == originals:
        logger.error(f"Not removing {path}: outside ORIGINALS_DIR")
        return
    with media_lock():
        resolved.unlink(missing_ok=True)
        delete_empty_directories(resolved.parent, originals)


def _may_be_upload(folder: str, name: str, path: str) -> bool:
    """Whether ``path`` can be an upload of ``name`` to ``folder``.

    If the name is taken, something is added to its end (``name (PPL-1).pdf``).
    """
    path = normalize_path(path).casefold()
    if posixpath.dirname(path) != normalize_path(folder or "/").casefold():
        return False
    stem, extension = posixpath.splitext(name.casefold())
    found_stem, found_extension = posixpath.splitext(posixpath.basename(path))
    return found_extension == extension and found_stem.startswith(stem)


def expects(drive: SourceDrive, item: SourceItem) -> bool:
    """Whether this new file may belong to an operation that is not finished.

    The sync can see a file before its document knows about it. It must not be
    indexed as a new document then.
    """
    running = FileOperation.global_objects.filter(drive=drive, status=Status.RUNNING)
    return any(
        operation.external_id == item.external_id
        if operation.external_id
        else _may_be_upload(operation.folder, operation.file_name, item.path)
        for operation in running
    )


def protects(location: DocumentLocation, adapter: SourceAdapter) -> bool:
    """Whether a report that the file ``location`` is gone has to be doubted.

    A listing that ran while paperless moved the file may have missed it in both
    places, so the source is asked again.
    """
    operation = FileOperation.global_objects.filter(
        document_id=location.document_id,
    ).first()
    if operation is None:
        return False
    if operation.status == Status.RUNNING:
        return (
            operation.merged_into is not None
            or adapter.exists(location.as_item())
            or bool(operation.path and adapter.stat_path(operation.path))
        )
    if (
        operation.finished_at is None
        or operation.finished_at < timezone.now() - PROTECT_WINDOW
    ):
        return False
    return adapter.exists(location.as_item())


def _recover_upload(job: _Job) -> bool:
    """Whether the file turned out to be in the source (the document then uses
    it). Raises :class:`Retry` if that can't be told yet."""
    operation = job.operation
    source = Path(job.document.source_path)
    sha256 = compute_checksum(source)
    logger.info("Looking for the upload of document %s", job.document.pk)
    if operation.external_id:
        uploaded = SourceItem(
            external_id=operation.external_id,
            path=operation.path,
            size=source.stat().st_size,
        )
        found = uploaded if job.adapter.exists(uploaded) else None
    elif not operation.path:
        found = None  # nothing was sent yet
    else:
        found = _find_upload(job, sha256)
    if found is None:
        operation.external_id = ""
        operation.path = ""
        operation.save(update_fields=["external_id", "path", "modified"])
        return False
    _switch_over(job, found, sha256)
    return True


def _find_upload(job: _Job, sha256: str) -> SourceItem | None:
    """Look for the content among the new files at the target of the upload."""
    from sources import backlog
    from sources.indexer import spec_item
    from sources.sync import SyncRunner

    drive, adapter = job.target.drive, job.adapter
    result = SyncRunner(drive).run(raise_errors=True)
    if result.status != "ok":
        raise Retry("Waiting for a sync of the source.")
    waiting = PendingItem.objects.filter(
        drive=drive,
        kind=PendingItem.Kind.NEW,
    ).exclude(status=PendingItem.Status.DONE)
    for pending in waiting.iterator():
        if not _may_be_upload(job.target.folder, job.target.name, pending.path):
            continue
        found = spec_item(backlog.spec_from_json(pending.spec))
        try:
            with adapter.fetch(found) as path:
                if compute_checksum(path) == sha256:
                    return found
        except ItemNotFound:
            continue
    return None


# --------------------------------------------------------------------------
# State for the API
# --------------------------------------------------------------------------


def state(operation: FileOperation) -> dict | None:
    """What the document view shows, ``None`` if there is nothing to say."""
    if operation.status == Status.IDLE or operation.indexing:
        return None
    drive = operation.drive
    path = operation.path if operation.status == Status.DONE else ""
    if not path and operation.file_name:
        path = posixpath.join(operation.folder or "/", operation.file_name)
    return {
        "status": operation.status,
        "kind": operation.kind,
        "cause": operation.cause,
        "target": f"/{drive.short_name}{path}" if drive and path else None,
        "drive": drive.pk if drive else None,
        "drive_name": drive.name if drive else None,
        "error": operation.error,
        "attempts": operation.attempts,
        "finished_at": operation.finished_at,
        "can_retry": operation.status in {Status.FAILED, Status.REFUSED, Status.QUEUED},
    }
