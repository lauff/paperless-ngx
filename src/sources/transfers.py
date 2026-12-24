"""Moving files between sources and into paperless' own storage (#193).

The queue (:mod:`sources.fileops`) decides what moves and when. Unless both
places support one atomic step, a move that crosses a border has these steps::

    1. copy      temporary file, checksum, then the final name at the target
    2. verify    the new file has the same content as the old one
    3. switch    one transaction: the document uses the new file, and the old
                 one is recorded as still to be removed (``old_file``)
    4. remove    only if the old file is unchanged and the new one is there

A crash is possible after each of them, and :func:`recover` continues:

* Before the switch the document uses the old file. A copy that is there
  already is used, one that is not finished never got its final name.
* After the switch only the removal is left. If the old file was changed
  meanwhile, or can't be removed, the document returns to it and the copy is
  removed (:func:`_undo`). So nothing is lost, and there never are two files
  that both count.

A file that can't be moved atomically within its source (a folder on another
file system) takes the same way, with the same source as origin and target.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import posixpath
import shutil
from contextlib import ExitStack
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from documents.caching import clear_document_caches
from documents.file_handling import create_source_path_directory
from documents.file_handling import generate_unique_filename
from documents.media_lock import media_lock
from documents.models import Document
from documents.utils import compute_checksum
from sources import conf
from sources import merging
from sources.adapters import SourceItem
from sources.backlog import SOURCE_DOWN
from sources.backlog import spec_from_json
from sources.backlog import spec_to_json
from sources.consumer import LocationSpec
from sources.exceptions import FileChanged
from sources.exceptions import ItemNotFound
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.fileops import Job
from sources.fileops import Retry
from sources.fileops import StartOver
from sources.fileops import SyncFirst
from sources.fileops import at_origin
from sources.fileops import check_copy
from sources.fileops import created
from sources.fileops import discard_copy
from sources.fileops import find_upload
from sources.fileops import finished
from sources.fileops import forget_copy
from sources.fileops import is_copy
from sources.fileops import is_unchanged
from sources.fileops import merge
from sources.fileops import moved_spec
from sources.fileops import names_of
from sources.fileops import place
from sources.fileops import remove_stored_copy
from sources.fileops import store
from sources.hashing import hash_file
from sources.indexer import spec_item
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PendingItem
from sources.ownership import share_with_source
from sources.versions import newest_version

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sources.adapters import SourceAdapter

logger = logging.getLogger("paperless.sources.fileops")

Status = FileOperation.Status
Kind = FileOperation.Kind

CHANGED = "The file was changed in the source."

#: Unfinished copies in ORIGINALS_DIR; the rest of the name is the operation.
TEMP_PREFIX = ".ppl-store-"


# --------------------------------------------------------------------------
# The old file
# --------------------------------------------------------------------------


def _sha256(job: Job) -> str:
    """SHA-256 of the file the document stands for."""
    return job.location.sha256 or newest_version(job.document).checksum


def _file_at_origin(job: Job) -> SourceItem:
    """The file as it is in its source now, unchanged."""
    location, origin = job.location, job.origin
    with at_origin(job):
        try:
            item = origin.stat(location.as_item())
        except ItemNotFound:
            msg = "The file is not in its place any more."
            raise SyncFirst(msg, location.drive_id) from None
        if not is_unchanged(origin, location, item):
            raise SyncFirst(CHANGED, location.drive_id)
    if item.path != location.path:
        # Moved by hand since the last sync: decide again from there.
        store_location(job.document, moved_spec(location, item))
        raise StartOver
    return item


@contextmanager
def _content(job: Job, item: SourceItem) -> Iterator[Path]:
    """The old file as a local path. Errors of the target pass unchanged."""
    with ExitStack() as stack:
        with at_origin(job):
            try:
                path = stack.enter_context(job.origin.fetch(item))
            except ItemNotFound as exc:
                raise SyncFirst(CHANGED, job.location.drive_id) from exc
        if item.modified is not None and path.is_relative_to(conf.tmp_dir()):
            # A downloaded copy: the new file keeps the date of the old one.
            times = item.modified.timestamp()
            os.utime(path, (times, times))
        yield path


# --------------------------------------------------------------------------
# Into another source
# --------------------------------------------------------------------------


def transfer(job: Job) -> None:
    """Move the file of the document into another source."""
    item = _file_at_origin(job)
    adapter = job.adapter
    taken: set[str] = set()
    if adapter.capabilities.move:
        neighbors = adapter.list_folder(job.target.folder)
        _check_overlap(job, item, neighbors)
        twin = merging.find_twin(
            job.document,
            # IDs and paths of different sources say nothing about each other.
            SourceItem(external_id="", path="", size=item.size),
            _sha256(job),
            neighbors,
            adapter,
        )
        if twin is not None:
            merge(job, twin, item)
            return
        taken = names_of(neighbors)
    if not _move_directly(job, item, taken):
        copy(job, item, taken)


def _move_directly(job: Job, item: SourceItem, taken: set[str]) -> bool:
    """One atomic step, if both sources support that. Returns whether it is
    done; nothing was changed otherwise."""

    def put(name: str) -> SourceItem:
        with at_origin(job):
            moved = job.origin.move_directly(
                item,
                job.adapter,
                job.target.folder,
                name,
            )
        if moved is None:
            raise NotAtomic(name)
        return moved

    try:
        moved = place(job, put, taken)
    except NotAtomic:
        forget_copy(job)
        return False
    except (FileChanged, ItemNotFound) as exc:
        raise SyncFirst(CHANGED, job.location.drive_id) from exc
    with transaction.atomic():
        _use_new_file(job, moved, _sha256(job))
        finished(job.operation)
    logger.info("Moved the file of document %s to %s", job.document.pk, moved.path)
    return True


def copy(job: Job, item: SourceItem, taken: set[str]) -> None:
    """Copy, verify, switch over and only then remove the old file."""
    operation, sha256 = job.operation, _sha256(job)
    # Also for a move within a source: from here on it is recovered like one.
    operation.kind = Kind.TRANSFER
    operation.old_drive_id = job.location.drive_id
    operation.save(update_fields=["kind", "old_drive", "modified"])
    folder, adapter = job.target.folder, job.adapter
    with _content(job, item) as path:
        found, quickxor, _size = hash_file(path)
        if found != sha256:
            raise SyncFirst(CHANGED, job.location.drive_id)
        copied = place(job, lambda name: adapter.upload(folder, name, path), taken)
        # Recorded at once, so a crash can't lead to a second copy.
        created(job, copied)
    logger.info("Copied the file of document %s to %s", job.document.pk, copied.path)
    check_copy(job, copied, sha256, quickxor)
    _switch(job, copied, sha256)
    remove_old_file(job)


def _switch(job: Job, copied: SourceItem, sha256: str) -> None:
    """From here on the document uses the new file."""
    old_file = spec_to_json(LocationSpec.of(job.location))
    with transaction.atomic():
        job.operation.old_file = old_file
        _use_new_file(job, copied, sha256)
    logger.debug("Document %s was switched over", job.document.pk)


def _use_new_file(job: Job, item: SourceItem, sha256: str) -> None:
    """Location and operation together (inside a transaction)."""
    operation, drive = job.operation, job.target.drive
    if item.external_id:
        _release_id(job, item.external_id)
    spec = LocationSpec(
        drive_id=drive.pk,
        location_id=job.location.pk,
        path=item.path,
        external_id=item.external_id,
        etag=item.etag or "",
        ctag=item.ctag or "",
        size=item.size,
        source_hash=item.source_hash or "",
        modified=item.modified,
        sha256=sha256,
    )
    other_source = job.location.drive_id != drive.pk
    job.location = store(job.document, spec)
    if other_source:
        share_with_source(job.document, drive.pk)
    operation.external_id = item.external_id
    operation.path = item.path
    operation.save(
        update_fields=["external_id", "path", "old_file", "modified"],
    )


def _release_id(job: Job, external_id: str) -> None:
    """IDs like inodes are used again: the file that had it before is gone, even
    if the sync does not know that yet."""
    previous = DocumentLocation.global_objects.filter(
        drive=job.target.drive,
        external_id=external_id,
    ).exclude(pk=job.location.pk)
    for location in previous.select_related("document"):
        present = location.status != DocumentLocation.Status.DELETED
        location.external_id = ""
        location.save(update_fields=["external_id"])
        if present and location.document.deleted_at is None:
            merging.discard(location.document)


def _check_overlap(job: Job, item: SourceItem, neighbors: list[SourceItem]) -> None:
    """Refuse if both sources show the same folder: the "identical" file at the
    target would be the file itself, and removing it would lose it."""
    if job.origin.type_key != job.adapter.type_key:
        return
    with at_origin(job):
        # The known ID can differ from the one a new file would get (inodes).
        current = job.origin.stat_path(item.path) or item
    for other in neighbors:
        if (other.external_id, other.size, other.modified) == (
            current.external_id,
            current.size,
            current.modified,
        ):
            msg = (
                f"{job.origin.drive.name!r} and {job.adapter.drive.name!r} contain "
                "the same folder, so the file already is at its target."
            )
            raise OperationRefused(msg)


# --------------------------------------------------------------------------
# Into paperless
# --------------------------------------------------------------------------


def store_in_paperless(job: Job) -> None:
    """Move the file of the document into paperless' own storage."""
    item, sha256 = _file_at_origin(job), _sha256(job)
    twin = merging.find_stored_twin(job.document, sha256, job.target.folder)
    if twin is not None:
        merge(job, twin, item)
        return
    temporary = _temporary(job.operation)
    temporary.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _content(job, item) as path:
            _copy_file(path, temporary)
        if compute_checksum(temporary) != sha256:
            raise SyncFirst(CHANGED, job.location.drive_id)
        # Before the transaction, see documents.media_lock
        with media_lock():
            _keep_as_original(job, temporary)
    finally:
        temporary.unlink(missing_ok=True)
    remove_old_file(job)


def _temporary(operation: FileOperation) -> Path:
    return Path(settings.ORIGINALS_DIR) / f"{TEMP_PREFIX}{operation.pk}"


def _copy_file(source: Path, target: Path) -> None:
    with source.open("rb") as original, target.open("wb") as copied:
        shutil.copyfileobj(original, copied, length=1024 * 1024)
        copied.flush()
        os.fsync(copied.fileno())
    times = source.stat()
    os.utime(target, ns=(times.st_atime_ns, times.st_mtime_ns))


def _keep_as_original(job: Job, temporary: Path) -> None:
    """Give the verified copy its name and switch over (under the media lock)."""
    operation = job.operation
    document = Document.global_objects.get(pk=job.document.pk)
    name = str(generate_unique_filename(document))
    if len(name) > Document.MAX_STORED_FILENAME_LENGTH:
        raise OperationRefused("The path in the storage of Paperless is too long.")
    job.trying(posixpath.join("/", name))
    target = Path(settings.ORIGINALS_DIR) / name
    create_source_path_directory(target)
    temporary.rename(target)  # nobody else takes the name under the lock
    logger.info("Stored the file of document %s as %s", document.pk, name)
    with transaction.atomic():
        operation.old_file = spec_to_json(LocationSpec.of(job.location))
        operation.save(update_fields=["old_file", "modified"])
        Document.global_objects.filter(pk=document.pk).update(
            filename=name,
            modified=timezone.now(),
        )
        # Not soft-deleted: from now on it is a normal document of paperless.
        DocumentLocation.global_objects.filter(pk=job.location.pk).hard_delete()
    job.location = None
    clear_document_caches(document.pk)


# --------------------------------------------------------------------------
# The last step
# --------------------------------------------------------------------------


def remove_old_file(job: Job) -> None:
    """The document uses the new file: remove the old one, or go back to it."""
    operation = job.operation
    old = spec_from_json(operation.old_file)
    if not _new_file_is_there(job):
        _undo(job, old)
        raise SyncFirst("The new file is gone. The old one was kept.", old.drive_id)
    if job.origin is not None:
        try:
            with at_origin(job):
                removed = _remove(job.origin, old)
        except OperationRefused:
            _undo(job, old)
            raise
        if not removed:
            _undo(job, old)
            raise SyncFirst(CHANGED, old.drive_id)
    finished(operation)
    logger.info("Document %s was moved to %s", job.document.pk, operation.path)
    if operation.kind == Kind.STORE:
        _sort_archive(job.document.pk)
    elif operation.old_drive_id == operation.drive_id:
        operation.kind = Kind.MOVE
        operation.save(update_fields=["kind"])


def _remove(origin: SourceAdapter, old: LocationSpec) -> bool:
    """Returns ``False`` if the file was changed and has to stay."""
    try:
        current = origin.stat(spec_item(old))
        if current.path != old.path:
            # Somebody moved it: it is a file of its own from now on.
            return True
        if not is_unchanged(origin, old, current):
            return False
        origin.delete(current)
    except ItemNotFound:
        pass
    except FileChanged:
        return False
    return True


def _new_file_is_there(job: Job) -> bool:
    if job.operation.kind == Kind.STORE:
        return merging.is_stored(Document.global_objects.get(pk=job.document.pk))
    if job.location is None:
        return False
    return job.adapter.exists(job.location.as_item())


def _undo(job: Job, old: LocationSpec) -> None:
    """Back to the old file, which was not touched. Can be repeated."""
    logger.info("Document %s goes back to %s", job.document.pk, old.path)
    operation, stored = job.operation, None
    if operation.kind == Kind.STORE:
        document = Document.global_objects.get(pk=job.document.pk)
        stored = Path(document.source_path) if document.filename else None
    elif job.location is not None:
        _discard_new_file(job)
        old = dataclasses.replace(old, location_id=job.location.pk)
    with transaction.atomic():
        job.location = store(job.document, old)
        if stored is None:
            forget_copy(job)
        else:
            Document.global_objects.filter(pk=job.document.pk).update(filename=None)
            # The path stays recorded until the copy is gone.
            operation.old_file = None
            operation.save(update_fields=["old_file", "modified"])
    if stored is not None:
        remove_stored_copy(stored)
        forget_copy(job)
    clear_document_caches(job.document.pk)


def _discard_new_file(job: Job) -> None:
    item = job.location.as_item()
    if job.adapter.capabilities.move:
        try:
            current = job.adapter.stat(item)
        except ItemNotFound:
            return
        if not is_unchanged(job.adapter, job.location, current):
            logger.warning("The copy %s was changed and stays", item.path)
            return
        item = current
    discard_copy(job, item)


def _sort_archive(document_id: int) -> None:
    """Upstream names the archived version like the original it has now."""
    from documents.file_moves import move_files_for_document

    move_files_for_document(document_id)


# --------------------------------------------------------------------------
# After a crash
# --------------------------------------------------------------------------


def recover(job: Job) -> bool:
    """Continue an interrupted move. Returns whether it is finished now;
    otherwise the document still has its old file and the move starts again."""
    operation = job.operation
    if operation.old_file is not None:
        remove_old_file(job)
        return True
    _temporary(operation).unlink(missing_ok=True)
    if job.location is None or not operation.path:
        return False
    if operation.kind == Kind.STORE:
        _remove_orphan(job)
        return False
    found, sha256 = _find_copy(job), _sha256(job)
    if found is None or not is_copy(job, found, sha256):
        forget_copy(job)
        return False
    _switch(job, found, sha256)
    remove_old_file(job)
    return True


def _find_copy(job: Job) -> SourceItem | None:
    """The new file, if the move got that far before it was interrupted."""
    operation, adapter, location = job.operation, job.adapter, job.location
    if not adapter.capabilities.move:
        if not operation.external_id:
            return find_upload(job, _sha256(job))
        copied = SourceItem(
            external_id=operation.external_id,
            path=operation.path,
            size=location.size,
        )
        return copied if adapter.exists(copied) else None
    found = adapter.stat_path(operation.path)
    if found is None or (
        operation.external_id and found.external_id != operation.external_id
    ):
        return None
    if operation.external_id:
        return found
    # Not recorded: it could also be a file that had the name before.
    same_file = Q(path=found.path) | Q(external_id=found.external_id)
    others = DocumentLocation.global_objects.filter(
        same_file,
        drive=job.target.drive,
        status=DocumentLocation.Status.PRESENT,
    )
    if found.size != location.size or others.exists():
        return None
    if PendingItem.objects.filter(
        drive=job.target.drive,
        path=found.path,
        status=PendingItem.Status.PROCESSING,
    ).exists():
        raise Retry("The file at the target is being indexed.")
    return found


def _remove_orphan(job: Job) -> None:
    """A copy in paperless' storage that no document uses yet."""
    name = job.operation.path.lstrip("/")
    path = Path(settings.ORIGINALS_DIR) / name
    with media_lock():
        used = Document.global_objects.filter(filename=name).exists()
        if not used and path.is_file() and compute_checksum(path) == _sha256(job):
            remove_stored_copy(path)
    forget_copy(job)


def source_removed() -> None:
    """The source a file was moved to, or from, was removed in the meantime."""
    for operation in FileOperation.global_objects.filter(
        status=Status.RUNNING,
        drive__isnull=True,
        old_file__isnull=False,
    ):
        old_drive_id = operation.old_drive_id
        if operation.kind == Kind.STORE:
            finished(operation)  # only the old file was not removed
        elif old_drive_id is not None:
            document = Document.global_objects.get(pk=operation.document_id)
            with transaction.atomic():
                store(document, spec_from_json(operation.old_file))
                operation.old_file = None
                operation.external_id = ""
                operation.path = ""
                operation.save()


# --------------------------------------------------------------------------
# For the sync
# --------------------------------------------------------------------------


def protects(
    operation: FileOperation,
    location: DocumentLocation,
    adapter: SourceAdapter,
) -> bool:
    """Whether a file that is reported as gone may be on its way (``adapter``:
    of the source that reports it)."""
    if operation.old_file is not None or operation.merged_into is not None:
        return True  # looked up again before anything is removed
    if adapter.exists(location.as_item()):
        return True
    if operation.kind == Kind.STORE or not operation.path or operation.drive is None:
        return False
    target = operation.drive.get_adapter()
    if not target.capabilities.move:
        return True  # moved directly at most; the operation will tell
    try:
        return target.stat_path(operation.path) is not None
    except SOURCE_DOWN:
        return True
