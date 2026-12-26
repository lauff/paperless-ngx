"""The event handler that keeps the index in line with a source (#33, #34).

Every file is a document of its own (#188). Nothing here writes to a source:
files are only read through ``adapter.fetch()`` into a temporary copy that the
consumer borrows.

Per event:

1. **Filter before download** (#33): include/exclude path rules of the drive,
   ignored files (by external ID) and file types the installed parsers
   support. A filtered file that is already indexed is treated as deleted
   ("newly excluded"); the file itself is never touched.
2. **Deleted:** the location is marked deleted and the document goes to the
   paperless trash, unless the file was only moved (:mod:`sources.moves`) or
   paperless holds an original of its own. A file that reappears restores it.
3. **Known file, same content:** path, name and metadata of the location are
   updated (move/rename), no reprocessing.
4. **Known file, new content:** always a new version of its own document
   (metadata kept).
5. **New file:** queued. The feeder then checks whether it is a known file
   that was moved here (:func:`sources.moves.resolve`), if possible before
   downloading it; everything else becomes a new document, also if another
   file has the same content.
   If the drive has the photo heuristic enabled (#36), a new image that
   looks like a photo is not consumed but recorded as ignored (reason
   ``heuristic``), see :mod:`sources.photos`.

Files to consume are not downloaded during the sync run: they go to the
backlog (:mod:`sources.backlog`), which downloads them into a temporary copy
and dispatches the consumption a few at a time (#35). The photo check runs
there, on the downloaded copy.

Handling is idempotent: a page may be processed again after an aborted run,
and a file queued twice ends up as one location.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import posixpath
import shutil
import uuid
from pathlib import Path
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.parsers import get_supported_file_extensions
from documents.utils import compute_checksum
from sources import backlog
from sources import conf
from sources import fileops
from sources import ignoring
from sources import moves
from sources.access import BORROWED_DIR
from sources.adapters import ChangeType
from sources.consumer import LocationSpec
from sources.handlers import EventHandler
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PendingItem
from sources.models import PhotoCheckExemption
from sources.ownership import set_initial_permissions
from sources.pathrules import RuleSet
from sources.photos import check_image
from sources.photos import is_image

if TYPE_CHECKING:
    from collections.abc import Callable

    from documents.models import Document
    from sources.adapters import ChangeEvent
    from sources.adapters import SourceAdapter
    from sources.adapters import SourceItem
    from sources.models import SourceDrive

logger = logging.getLogger("paperless.sources.indexer")

PendingKind = PendingItem.Kind

#: Pause before a file is looked at again that may be a running upload.
UPLOAD_CHECK_SECONDS = 60
#: How often a file is matched again after another copy took over its document.
MOVE_RETRIES = 5


def dispatch_consume(
    input_doc: ConsumableDocument,
    overrides: DocumentMetadataOverrides,
) -> None:
    """Queue ``consume_file`` once the current transaction has committed.

    Keyword arguments and the header give the task list the file name, owner
    and trigger. The backlog token is also the task ID, so the backlog finds
    the task of an interrupted consumption (#185).
    """
    from documents.models import PaperlessTask
    from documents.tasks import consume_file

    token = (input_doc.source_location or {}).get("pending")
    transaction.on_commit(
        lambda: consume_file.apply_async(
            kwargs={"input_doc": input_doc, "overrides": overrides},
            headers={"trigger_source": PaperlessTask.TriggerSource.FOLDER_CONSUME},
            task_id=token or None,
        ),
    )


def spec_item(spec: LocationSpec) -> SourceItem:
    """The file described by a location spec, for adapter calls."""
    from sources.adapters import SourceItem

    return SourceItem(
        external_id=spec.external_id,
        path=spec.path,
        size=spec.size,
        etag=spec.etag or None,
        ctag=spec.ctag or None,
        sha256=spec.sha256 or None,
        source_hash=spec.source_hash or None,
        modified=spec.modified,
    )


def workflow_path(drive: SourceDrive, path: str) -> PurePosixPath:
    """Path shown to workflow path filters: ``/<drive short name>/<path>``."""
    return PurePosixPath(f"/{drive.short_name}{path}")


class IndexingHandler(EventHandler):
    def __init__(
        self,
        drive: SourceDrive,
        *,
        adapter: SourceAdapter | None = None,
        dispatch: Callable[[ConsumableDocument, DocumentMetadataOverrides], None]
        | None = None,
    ) -> None:
        super().__init__(drive)
        self.adapter = adapter if adapter is not None else drive.get_adapter()
        self.dispatch = dispatch or dispatch_consume
        self.rules = RuleSet.from_drive(drive)
        self.ignored = set(
            IgnoredItem.objects.filter(drive=drive).values_list(
                "external_id",
                flat=True,
            ),
        )
        self.extensions = frozenset(
            ext.lower() for ext in get_supported_file_extensions()
        )
        self.photo_check = bool(getattr(drive, "photo_heuristic", False))
        self.photo_exempt: set[str] = (
            set(
                PhotoCheckExemption.objects.filter(drive=drive).values_list(
                    "external_id",
                    flat=True,
                ),
            )
            if self.photo_check
            else set()
        )

    # --- entry points ----------------------------------------------------

    def handle(self, event: ChangeEvent) -> str:
        item = event.item
        location = self._location(item)
        if event.type == ChangeType.DELETED:
            backlog.discard(self.drive, item.external_id, item.path)
            return self._remove(location) if location else "skipped"
        if (
            location is not None
            and item.external_id not in self.ignored
            and ignoring.ignored_file(location) is not None
        ):
            # Ignored since this run began (#216): do not bring it back.
            self.ignored.add(item.external_id)
        reason = self.filter_reason(item)
        if reason:
            backlog.discard(self.drive, item.external_id, item.path)
            if (
                location is not None
                and self._remove(location, vanished=False) == "deleted"
            ):
                return "excluded"
            return reason
        if location is None:
            return self._new(item)
        return self._known(location, item)

    def finish_reset(self, seen_external_ids: set[str]) -> int:
        gone = (
            DocumentLocation.objects.filter(
                drive=self.drive,
                status=DocumentLocation.Status.PRESENT,
            )
            .exclude(external_id="")
            .exclude(external_id__in=seen_external_ids)
        )
        backlog.discard_unseen(self.drive, seen_external_ids)
        return sum(1 for location in list(gone) if self._remove(location) != "skipped")

    # --- filter (#33) ----------------------------------------------------

    def filter_reason(self, item: SourceItem) -> str | None:
        """Why the file is not indexed, or ``None``. Needs no download."""
        if item.external_id in self.ignored:
            return "ignored"
        if not self.rules.is_included(item.path):
            return "filtered"
        suffix = posixpath.splitext(item.path)[1].lower()
        if suffix not in self.extensions:
            return "unsupported"
        return None

    # --- helpers ---------------------------------------------------------

    def _location(self, item: SourceItem) -> DocumentLocation | None:
        if not item.external_id:
            return None
        return (
            DocumentLocation.global_objects.filter(
                drive=self.drive,
                external_id=item.external_id,
            )
            .select_related("document")
            .first()
        )

    def _spec(self, item: SourceItem, location_id: int | None = None) -> LocationSpec:
        return LocationSpec(
            drive_id=self.drive.pk,
            path=item.path,
            external_id=item.external_id,
            etag=item.etag or "",
            ctag=item.ctag or "",
            size=item.size,
            source_hash=item.source_hash or "",
            modified=item.modified,
            sha256=item.sha256 or "",
            location_id=location_id,
        )

    @staticmethod
    def content_changed(location: DocumentLocation, item: SourceItem) -> bool:
        """Compare by the strongest fingerprint both sides have."""
        if item.sha256 and location.sha256:
            return item.sha256 != location.sha256
        if item.source_hash and location.source_hash:
            return item.source_hash != location.source_hash
        if item.ctag and location.ctag:
            return item.ctag != location.ctag
        if (
            item.size is not None
            and location.size is not None
            and item.size != location.size
        ):
            return True
        if item.modified and location.modified:
            return item.modified != location.modified
        return False

    def _same_file_with_new_id(self, item: SourceItem) -> DocumentLocation | None:
        """The indexed file at the same path with the same content.

        External IDs can change without the file (e.g. a folder that was
        mounted again or restored from a backup); a path holds only one file.
        """
        content = DocumentLocation.global_objects.filter(size=item.size)
        if item.size is not None and item.sha256:
            content = content.filter(sha256=item.sha256)
        elif item.size is not None and item.source_hash:
            content = content.filter(source_hash=item.source_hash)
        else:
            return None
        return (
            content.filter(
                drive=self.drive,
                path=item.path,
                status=DocumentLocation.Status.PRESENT,
            )
            .exclude(external_id=item.external_id)
            .select_related("document")
            .first()
        )

    def _orphaned(self, document: Document) -> bool:
        """No present location left and no original stored by paperless."""
        if document.filename:
            return False
        return not DocumentLocation.objects.filter(
            document=document,
            status=DocumentLocation.Status.PRESENT,
        ).exists()

    def _trash_if_orphaned(self, document: Document) -> None:
        if document.deleted_at is None and self._orphaned(document):
            logger.info(f"Moving {document} to the trash: its last file is gone")
            document.delete()

    # --- event handling (#34) ---------------------------------------------

    def _remove(self, location: DocumentLocation, *, vanished: bool = True) -> str:
        """The file is gone, or (not ``vanished``) no longer to be indexed."""
        if location.status == DocumentLocation.Status.DELETED:
            return "skipped"
        if vanished and fileops.protects(location, self.adapter):
            return "skipped"
        location.status = DocumentLocation.Status.DELETED
        location.gone_at = timezone.now()
        location.save(update_fields=["status", "gone_at"])
        if vanished and moves.follow_copy(location):
            return "moved"
        from documents.models import Document

        document = Document.global_objects.get(pk=location.document_id)
        self._trash_if_orphaned(document)
        return "deleted"

    def _known(self, location: DocumentLocation, item: SourceItem) -> str:
        user_trashed = (
            location.deleted_at is not None
            and location.status == DocumentLocation.Status.PRESENT
        )
        if user_trashed:
            # The user moved the document to the trash; leave it there. Its path is
            # needed to delete or to ignore the file.
            if location.path != item.path and not self.content_changed(location, item):
                location.path, location.file_name = item.path, ""
                location.save(update_fields=["path", "file_name"])
            return "trashed"
        if self.content_changed(location, item):
            return self._modified(location, item)
        moved = location.path != item.path
        reappeared = location.status != DocumentLocation.Status.PRESENT
        store_location(location.document, self._spec(item, location.pk))
        if reappeared:
            return "restored"
        return "moved" if moved else "unchanged"

    def _modified(self, location: DocumentLocation, item: SourceItem) -> str:
        if location.status == DocumentLocation.Status.DELETED:
            if location.path != item.path:
                # Another file that got the ID of a deleted one (e.g. an inode).
                location.external_id = ""
                location.save(update_fields=["external_id"])
                return self._new(item)
            # The file is back with new content; keep the old fingerprint, so
            # it still counts as changed until the new version is indexed.
            store_location(
                location.document,
                dataclasses.replace(
                    LocationSpec.of(location),
                    location_id=location.pk,
                ),
            )
        self._enqueue(
            self._spec(item, location.pk),
            kind=PendingKind.MODIFIED,
            document_id=location.document_id,
        )
        return "modified"

    def _new(self, item: SourceItem) -> str:
        same = self._same_file_with_new_id(item)
        if same is not None and same.deleted_at is not None:
            same.external_id = item.external_id
            same.save(update_fields=["external_id"])
            return "trashed"
        if same is not None:
            store_location(same.document, self._spec(item, same.pk))
            return "unchanged"
        self._enqueue(self._spec(item))
        return "queued"

    # --- photo heuristic (#36) --------------------------------------------

    def _looks_like_photo(self, item: SourceItem, copy: Path) -> bool:
        """Check a new image; a photo is recorded as ignored and its copy removed.

        Only new files are checked: a file that is already indexed stays,
        and a file the user re-included is exempt.
        """
        if (
            not self.photo_check
            or not item.external_id
            or item.external_id in self.photo_exempt
            or not is_image(item.path)
        ):
            return False
        verdict = check_image(copy)
        if not verdict.is_photo:
            logger.debug(f"Photo check: indexing {item.path} ({verdict.describe()})")
            return False
        IgnoredItem.objects.get_or_create(
            drive=self.drive,
            external_id=item.external_id,
            defaults={"path": item.path, "reason": IgnoredItem.Reason.HEURISTIC},
        )
        self.ignored.add(item.external_id)
        copy.unlink(missing_ok=True)
        logger.info(f"Skipping {item.path}: looks like a photo ({verdict.describe()})")
        return True

    # --- consumption -----------------------------------------------------

    def borrow(self, item: SourceItem) -> Path:
        """Copy the file into the temporary directory for the consumer.

        The adapter only reads; for local sources ``fetch`` yields the real
        path, which is opened read-only by ``shutil.copyfile``.
        """
        base = conf.tmp_dir() / BORROWED_DIR
        base.mkdir(parents=True, exist_ok=True)
        suffix = posixpath.splitext(item.path)[1].lower()
        target = base / f"{uuid.uuid4().hex}{suffix}"
        with self.adapter.fetch(item) as source:
            shutil.copyfile(source, target)
        if item.modified is not None:
            stamp = item.modified.timestamp()
            os.utime(target, (stamp, stamp))
        return target

    def _enqueue(
        self,
        spec: LocationSpec,
        *,
        kind: str = "new",
        document_id: int | None = None,
    ) -> None:
        """Put the file into the backlog; recent changes go first."""
        backlog.enqueue(
            self.drive,
            spec,
            kind=kind,
            document_id=document_id,
            priority=(
                backlog.PRIORITY_BACKLOG
                if self.full_listing
                else backlog.PRIORITY_CHANGE
            ),
        )

    def consume_pending(self, pending: PendingItem) -> None:
        """Download a backlog file and dispatch its consumption (feeder)."""
        spec = backlog.spec_from_json(pending.spec, token=pending.token)
        item = spec_item(spec)
        if (
            item.external_id
            and IgnoredItem.objects.filter(
                drive=self.drive,
                external_id=item.external_id,
            ).exists()
        ):
            # Ignored while a sync was running that still queued it (#175).
            self._drop(pending)
            return
        if pending.kind == PendingKind.MODIFIED:
            location = (
                DocumentLocation.global_objects.filter(pk=spec.location_id)
                .select_related("document")
                .first()
            )
            if location is not None:
                if location.document.deleted_at is not None:
                    # In the trash since it was queued.
                    self._drop(pending)
                    return
                self._queue(item, spec, root_document_id=location.document_id)
                return
            spec = dataclasses.replace(spec, location_id=None)
        self._consume_new(pending, item, spec)

    @staticmethod
    def _drop(pending: PendingItem) -> None:
        PendingItem.objects.filter(pk=pending.pk, token=pending.token).delete()

    def _consume_new(
        self,
        pending: PendingItem,
        item: SourceItem,
        spec: LocationSpec,
    ) -> None:
        known = self._location(item)
        if known is not None:
            # Indexed since it was queued, e.g. an upload of paperless itself.
            backlog.complete(pending.token)
            self._known(known, item)
            return
        if fileops.expects(self.drive, item):
            backlog.hold(pending, seconds=UPLOAD_CHECK_SECONDS)
            return
        if self._handled_as_move(pending, spec):
            return
        copy = self.borrow(item)
        try:
            sha256 = compute_checksum(copy)
            if sha256 != spec.sha256:  # not known before the download
                spec = dataclasses.replace(spec, sha256=sha256)
                if self._handled_as_move(pending, spec):
                    copy.unlink(missing_ok=True)
                    return
            if self._looks_like_photo(item, copy):
                # Ignored from now on; nothing left to consume.
                self._drop(pending)
                return
            self._queue(item, spec, copy=copy)
        except BaseException:
            copy.unlink(missing_ok=True)
            raise

    def _handled_as_move(self, pending: PendingItem, spec: LocationSpec) -> bool:
        """Whether the file was moved here, or has to wait to find that out."""
        for _ in range(MOVE_RETRIES):
            decision = moves.resolve(spec)
            if decision.take_over is None:
                break
            if moves.take_over(decision.take_over, spec) is not None:
                return True
            # Another copy of the file was faster: look again.
        if decision.wait_for is None:
            return False
        since = pending.waiting_since
        if since is not None and timezone.now() - since >= moves.MOVE_WINDOW:
            logger.info(
                "%s waited long enough for %s, indexing it as a new document",
                spec.path,
                decision.wait_for,
            )
            return False
        backlog.hold(pending, spec=spec, waiting_for=decision.wait_for)
        return True

    def _queue(
        self,
        item: SourceItem,
        spec: LocationSpec,
        *,
        root_document_id: int | None = None,
        copy: Path | None = None,
    ) -> None:
        copy = copy if copy is not None else self.borrow(item)
        overrides = DocumentMetadataOverrides(filename=item.name)
        if root_document_id is None:  # a new version keeps the document's
            set_initial_permissions(overrides, self.drive)
        input_doc = ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=copy,
            original_path=workflow_path(self.drive, item.path),
            root_document_id=root_document_id,
            source_location=spec.as_dict(),
        )
        self.dispatch(input_doc, overrides)
