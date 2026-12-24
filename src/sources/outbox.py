"""Upload path back to the sources (Epic #12, #45-#48).

A new upload (app, scanner, mail, API, consume folder) is consumed exactly as
upstream does it. Its original is stored in ``ORIGINALS_DIR`` like every
upstream document; that stored file *is* the outbox. Download, preview,
workflows, AI tools etc. therefore work unchanged while the document waits.

When the upload is approved, the original is written **once** as a new file
into the source chosen by the document's storage path (first segment = drive
short name). Afterwards the document is switched to the new file: it gets a
``DocumentLocation``, ``filename`` is cleared and paperless' stored copy is
removed. From then on it is an indexed document like any other, and nothing
ever writes to the source again: later changes to metadata or the storage
path have no effect on the file (upstream's file mover skips documents
without ``filename``).

Flow of an :class:`~sources.models.OutboxItem`::

    waiting ──approve──> queued ──task──> uploading ──> done
       ^  \\                                   │
       │   └─ invalid target ──> failed        └─ source error ──> queued (retried)
       └────────── document changed ──────────┘

Guarantees:

* Nothing in this module moves, renames, overwrites or deletes a file in a
  source. ``SourceAdapter.upload`` creates a new file with conflict behavior
  "rename".
* At most one upload per document: the ``uploading`` status is the marker of
  a started upload, and a per-item file lock tells a running upload from a
  crashed one. After a crash the uploaded file is looked up before anything is
  uploaded again: by the recorded file ID or, if the crash came before that was
  stored, among the new files at the target (:func:`_recover`).
* The sync never imports the uploaded file a second time (#48): while an upload
  is in progress, new files at its target wait (:func:`expects`). An identical
  file anywhere else is a document of its own and never mistaken for the upload.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import posixpath
from pathlib import Path

from django.conf import settings
from django.db import transaction
from filelock import FileLock
from filelock import Timeout

from documents.file_handling import delete_empty_directories
from documents.file_handling import format_filename
from documents.media_lock import media_lock
from documents.models import Document
from documents.utils import compute_checksum
from sources import conf
from sources.adapters import SourceItem
from sources.adapters import normalize_path
from sources.consumer import LocationSpec
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceError
from sources.exceptions import UnknownAdapter
from sources.exceptions import UploadNotSupported
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import OutboxItem
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.ownership import share_with_source
from sources.pathrules import RuleSet

logger = logging.getLogger("paperless.sources.outbox")

Status = OutboxItem.Status

#: Statuses in which the target is (re-)evaluated when the document changes.
OPEN_STATUSES = (Status.WAITING, Status.FAILED)


class TargetError(SourceError):
    """The upload target of a document is missing or invalid."""


class UploadPending(SourceError):
    """A crashed upload may have reached the source; check again later."""


@dataclasses.dataclass(frozen=True)
class Target:
    """Where an upload goes: ``name`` in ``folder`` (source path) of ``drive``."""

    drive: SourceDrive
    folder: str
    name: str

    @property
    def path(self) -> str:
        return posixpath.join(self.folder, self.name)

    @property
    def display(self) -> str:
        """``/<short name><path>``, the form workflow path filters see."""
        return f"/{self.drive.short_name}{self.path}"


# --------------------------------------------------------------------------
# Registration (#45)
# --------------------------------------------------------------------------


def register_upload(document: Document) -> OutboxItem | None:
    """Put a freshly consumed upload into the outbox.

    Called from the ``document_consumption_finished`` signal, inside the
    consumer's transaction. Index-only documents (they already have a
    location), new versions of existing documents and everything consumed
    while uploads are disabled are left alone.
    """
    if not conf.upload_enabled():
        return None
    if document.root_document_id is not None:
        return None
    if DocumentLocation.global_objects.filter(document=document).exists():
        return None
    item, _ = OutboxItem.objects.get_or_create(document=document)
    item_id = item.pk
    # Tags (inbox tag), storage path and workflows are applied by other
    # handlers of the same signal; evaluate once everything is committed.
    transaction.on_commit(lambda: evaluate_by_id(item_id))
    logger.info(f"Document {document.pk} waits in the upload outbox")
    return item


# --------------------------------------------------------------------------
# Target (#46)
# --------------------------------------------------------------------------


def target_template(document: Document) -> str:
    if document.storage_path_id is not None:
        return document.storage_path.path
    return conf.upload_default_path()


def resolve_target(document: Document) -> Target:
    """Render the document's storage path into an upload target.

    The rendered path is ``<drive short name>/<folders>/<file name>``; the
    file extension is appended as upstream does for stored originals. Only
    reads: rendering uses upstream's templating, nothing is moved.

    Raises :class:`TargetError` with a readable message.
    """
    template = target_template(document)
    if not template:
        msg = (
            "The document has no storage path and no default upload path "
            "(PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH) is set."
        )
        raise TargetError(msg)
    rendered = format_filename(document, template)
    if not rendered:
        msg = f"The storage path {template!r} could not be rendered."
        raise TargetError(msg)
    segments = [s for s in rendered.replace("\\", "/").split("/") if s not in {"", "."}]
    if ".." in segments:
        msg = f"The upload path {rendered!r} must not contain '..'."
        raise TargetError(msg)
    if len(segments) < 2:
        msg = (
            f"The upload path {rendered!r} needs the short name of a source "
            "as first segment, followed by the file name."
        )
        raise TargetError(msg)
    short_name, *folders, stem = segments
    drive = (
        SourceDrive.objects.select_related("account")
        .filter(short_name=short_name)
        .first()
    )
    if drive is None:
        msg = f"There is no source with the short name {short_name!r}."
        raise TargetError(msg)
    if not drive.active:
        msg = f"The source {drive.name!r} is inactive."
        raise TargetError(msg)
    target = Target(
        drive=drive,
        folder=normalize_path("/".join(folders)),
        name=f"{stem}{document.file_type}",
    )
    try:
        adapter = drive.get_adapter()
    except UnknownAdapter as exc:
        raise TargetError(f"The source {drive.name!r} is not available: {exc}") from exc
    if not adapter.can_upload():
        msg = f"The source {drive.name!r} does not accept uploads."
        raise TargetError(msg)
    if not RuleSet.from_drive(drive).is_included(target.path):
        # The sync would remove the file from the index again right away.
        msg = (
            f"{target.display} is excluded by the path rules of "
            f"{drive.name!r}; choose a folder that is indexed."
        )
        raise TargetError(msg)
    return target


# --------------------------------------------------------------------------
# Approval (#47)
# --------------------------------------------------------------------------


def is_approved(item: OutboxItem) -> bool:
    """Whether the upload may go to the source.

    An explicit approval (API) counts in every mode. ``inbox``: no inbox tag
    left on the document (workflows can remove it too); ``immediate``:
    always; ``manual``: only explicit approvals.
    """
    if item.approved_at is not None:
        return True
    mode = conf.upload_approval()
    if mode == "immediate":
        return True
    if mode == "inbox":
        return not item.document.tags.filter(is_inbox_tag=True).exists()
    return False


def evaluate_by_id(item_id: int) -> str | None:
    item = (
        OutboxItem.objects.select_related("document", "document__storage_path")
        .filter(pk=item_id)
        .first()
    )
    return evaluate(item) if item is not None else None


def evaluate(item: OutboxItem) -> str:
    """Re-check target and approval of an open item; queue it if both fit.

    Returns the new status. Items that are queued, uploading or done are not
    touched: a target is fixed once the upload has been queued.
    """
    if item.status not in OPEN_STATUSES:
        return item.status
    document = item.document
    if document.deleted_at is not None or not document.filename:
        return item.status
    target: Target | None = None
    error = ""
    try:
        target = resolve_target(document)
    except TargetError as exc:
        error = str(exc)
    approved = is_approved(item)
    if target is None:
        status = Status.FAILED
    elif approved:
        status = Status.QUEUED
    else:
        status = Status.WAITING
    changes = {
        "status": status,
        "error": error,
        "drive": target.drive if target else None,
        "folder": target.folder if target else "",
        "file_name": target.name if target else "",
    }
    if status == Status.QUEUED and item.approved_at is None:
        changes["approved_at"] = _now()
    # Conditional update: never overwrite a concurrent switch to queued/uploading
    updated = OutboxItem.objects.filter(pk=item.pk, status__in=OPEN_STATUSES).update(
        modified=_now(),
        **changes,
    )
    if not updated:
        item.refresh_from_db()
        return item.status
    for key, value in changes.items():
        setattr(item, key, value)
    if status == Status.QUEUED:
        queue_upload(item.pk)
    elif error:
        logger.info(f"Upload of document {document.pk} not possible yet: {error}")
    return status


def approve(item: OutboxItem) -> str:
    """Explicit approval (``manual`` mode, or to retry a failed item)."""
    if item.status in OPEN_STATUSES:
        OutboxItem.objects.filter(pk=item.pk).update(approved_at=_now())
        item.refresh_from_db()
        return evaluate(item)
    if item.status == Status.QUEUED:
        queue_upload(item.pk)
    return item.status


def queue_upload(item_id: int) -> None:
    from sources.tasks import upload_document

    transaction.on_commit(lambda: upload_document.delay(item_id))


def process_outbox() -> dict[str, int]:
    """Periodic run: evaluate open items, (re-)queue queued ones and pick up
    crashed uploads. Catches approvals that sent no signal (e.g. bulk edits)
    and retries uploads that failed because a source was unavailable."""
    counts: dict[str, int] = {}
    items = (
        OutboxItem.objects.exclude(status=Status.DONE)
        .select_related("document", "document__storage_path")
        .order_by("pk")
    )
    for item in items:
        if item.status in OPEN_STATUSES:
            status = evaluate(item)
        else:  # queued, or uploading after a crash
            queue_upload(item.pk)
            status = "requeued"
        counts[status] = counts.get(status, 0) + 1
    return counts


# --------------------------------------------------------------------------
# Upload and switch-over (#47, #48)
# --------------------------------------------------------------------------


def _lock(item_id: int) -> FileLock:
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / f"outbox-{item_id}.lock"))


def upload(item_id: int) -> str:
    """Upload one approved document. Returns a short outcome for the task log.

    Raises :class:`~sources.exceptions.SourceError` (the item goes back to
    ``queued`` and is retried) or :class:`UploadPending` (a crashed upload
    is still being checked).
    """
    lock = _lock(item_id)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return "busy"
    try:
        return _upload_locked(item_id)
    finally:
        lock.release()


def _upload_locked(item_id: int) -> str:
    from sources import splitting

    if splitting.in_the_way():
        return "waiting"  # stays queued, the periodic run comes back to it
    with transaction.atomic():
        item = (
            # of=("self",): ``drive`` is nullable, and PostgreSQL refuses
            # FOR UPDATE on the nullable side of an outer join (#153)
            OutboxItem.objects.select_for_update(of=("self",))
            .filter(pk=item_id)
            .select_related("drive")
            .first()
        )
        if item is None:
            return "gone"
        if item.status not in {Status.QUEUED, Status.UPLOADING}:
            return str(item.status)
        document = Document.global_objects.select_related("storage_path").get(
            pk=item.document_id,
        )
        if document.deleted_at is not None:
            item.status = Status.WAITING
            item.error = "The document is in the trash."
            item.save(update_fields=["status", "error", "modified"])
            return "trashed"
        recovering = item.status == Status.UPLOADING
        if recovering and item.drive is not None:
            target = Target(item.drive, item.folder or "/", item.file_name)
        else:
            try:
                target = resolve_target(document)
            except TargetError as exc:
                item.status = Status.FAILED
                item.error = str(exc)
                item.save(update_fields=["status", "error", "modified"])
                return "failed"
        item.status = Status.UPLOADING
        item.drive = target.drive
        item.folder = target.folder
        item.file_name = target.name
        item.attempts += 1
        item.save()

    if recovering and _recover(item, document, target):
        return "done"

    if not document.filename:
        # Defensive: nothing left to upload; never guess.
        _set(item, Status.FAILED, "The document has no stored original to upload.")
        return "failed"
    source = Path(document.source_path)
    sha256 = compute_checksum(source)
    adapter = target.drive.get_adapter()
    try:
        uploaded = adapter.upload(target.folder, target.name, source)
    except (UploadNotSupported, ValueError) as exc:
        _set(item, Status.FAILED, str(exc))
        return "failed"
    except SourceError as exc:
        # Nothing was created (adapters clean up partial uploads): retry later.
        _set(item, Status.QUEUED, f"{type(exc).__name__}: {exc}")
        raise
    logger.info(
        f"Uploaded document {document.pk} to {target.drive.short_name}:{uploaded.path}",
    )
    # Recorded at once, so a crash from here on can't lead to a second upload.
    item.external_id = uploaded.external_id
    item.path = uploaded.path
    item.save(update_fields=["external_id", "path", "modified"])
    _switch_over(item, document, target.drive, uploaded, sha256)
    return "done"


def _set(item: OutboxItem, status: str, error: str) -> None:
    item.status = status
    item.error = error
    item.save(update_fields=["status", "error", "modified"])


def _may_be_upload(folder: str, name: str, path: str) -> bool:
    """Whether ``path`` can be an upload of ``name`` to ``folder``.

    A source picks another name if the target exists, always by adding
    something to the end of the name (``name (1).pdf``).
    """
    path = normalize_path(path).casefold()
    if posixpath.dirname(path) != normalize_path(folder or "/").casefold():
        return False
    stem, extension = posixpath.splitext(name.casefold())
    found_stem, found_extension = posixpath.splitext(posixpath.basename(path))
    return found_extension == extension and found_stem.startswith(stem)


def expects(drive: SourceDrive, item: SourceItem) -> bool:
    """Whether this new file may be an upload that is not finished yet.

    The sync can see an uploaded file before the document is switched over to
    it. The file must not be indexed as a new document then.
    """
    uploads = OutboxItem.objects.filter(drive=drive, status=Status.UPLOADING)
    return any(
        upload.external_id == item.external_id
        if upload.external_id
        else _may_be_upload(upload.folder, upload.file_name, item.path)
        for upload in uploads
    )


def _recover(item: OutboxItem, document: Document, target: Target) -> bool:
    """A previous upload of ``item`` was interrupted after it started.

    Returns ``True`` if the file turned out to be in the source (the document
    then uses it) and ``False`` if the upload can safely be repeated. Raises
    :class:`UploadPending` if that can't be told yet.
    """
    if not document.filename:
        return False
    drive = target.drive
    sha256 = compute_checksum(Path(document.source_path))
    logger.info("Checking %s for the upload of document %s", drive, document.pk)
    if item.external_id:
        uploaded = SourceItem(
            external_id=item.external_id,
            path=item.path,
            size=Path(document.source_path).stat().st_size,
        )
        found = uploaded if drive.get_adapter().exists(uploaded) else None
    else:
        found = _find_upload(item, target, sha256)
    if found is None:
        item.external_id = ""
        item.path = ""
        item.save(update_fields=["external_id", "path", "modified"])
        return False
    _switch_over(item, document, drive, found, sha256)
    return True


def _find_upload(item: OutboxItem, target: Target, sha256: str) -> SourceItem | None:
    """Look for the content among the new files at the target of the upload."""
    from sources import backlog
    from sources.indexer import spec_item
    from sources.sync import SyncRunner

    result = SyncRunner(target.drive).run(raise_errors=True)
    if result.status != "ok":
        _set(item, Status.UPLOADING, "Waiting for a sync of the source.")
        msg = f"Could not sync {target.drive}: {result.status}"
        raise UploadPending(msg)
    adapter = target.drive.get_adapter()
    waiting = PendingItem.objects.filter(
        drive=target.drive,
        kind=PendingItem.Kind.NEW,
    ).exclude(status=PendingItem.Status.DONE)
    for pending in waiting.iterator():
        if not _may_be_upload(target.folder, target.name, pending.path):
            continue
        found = spec_item(backlog.spec_from_json(pending.spec))
        try:
            with adapter.fetch(found) as path:
                if compute_checksum(path) == sha256:
                    return found
        except ItemNotFound:
            continue
    return None


def _switch_over(
    item: OutboxItem,
    document: Document,
    drive: SourceDrive,
    uploaded: SourceItem,
    sha256: str,
) -> None:
    """Let the document use the new file and leave the outbox.

    The location and the end of paperless' own copy are stored together: a
    document never has both. The stored file is removed afterwards.
    """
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
    stored = Path(document.source_path) if document.filename else None
    with transaction.atomic():
        location = store_location(document, spec)
        share_with_source(document, drive.pk)
        Document.global_objects.filter(pk=document.pk).update(filename=None)
        item.status = Status.DONE
        item.error = ""
        item.external_id = location.external_id
        item.path = location.path
        item.drive_id = location.drive_id
        item.uploaded_at = _now()
        item.save()
        if stored is not None:
            transaction.on_commit(lambda: _remove_stored_copy(stored))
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


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


# --------------------------------------------------------------------------
# State for the API (#46: target preview)
# --------------------------------------------------------------------------


def upload_state(item: OutboxItem) -> dict:
    """What the document view shows about an upload.

    For open items the target is rendered live from the current storage
    path, so the preview follows edits before they are saved by a sync.
    """
    target: str | None = None
    drive: SourceDrive | None = item.drive
    error = item.error
    if item.status in OPEN_STATUSES and item.document.filename:
        try:
            resolved = resolve_target(item.document)
        except TargetError as exc:
            drive, error = None, str(exc)
        else:
            drive, target, error = resolved.drive, resolved.display, ""
    elif drive is not None:
        path = item.path or posixpath.join(item.folder or "/", item.file_name)
        target = f"/{drive.short_name}{path}"
    return {
        "status": item.status,
        "approval": conf.upload_approval(),
        "approved": item.approved_at is not None or item.status not in OPEN_STATUSES,
        "target": target,
        "drive": drive.pk if drive else None,
        "drive_name": drive.name if drive else None,
        "error": error,
        "attempts": item.attempts,
        "uploaded_at": item.uploaded_at,
    }
