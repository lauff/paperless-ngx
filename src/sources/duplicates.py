"""Duplicates: identical files are one document with several locations (#39).

Files with the same content (size plus SHA-256, or size plus the source's
own hash such as Graph's ``quickXorHash``) belong to one ``Document``. Every
file is a ``DocumentLocation`` of it, so tags, correspondent, custom fields
etc. are shared by all copies.

* :func:`find_duplicate` looks up the document for a content fingerprint. The
  sync calls it *before* downloading when the source reports a hash, so a
  second copy is never downloaded or OCRed.
* :func:`stop_if_duplicate` is the consumer hook for index-only inputs: when
  the borrowed copy matches an existing document (e.g. two copies were queued
  in the same sync run), the location is attached to that document and
  consumption stops instead of creating a second document. It replaces
  upstream's duplicate handling for source files only; uploads keep it.
* :func:`store_location` creates or moves the ``DocumentLocation`` row.

A matching document in the trash is restored. Splitting a modified copy off
its group is done by the event handling: it consumes the new content with
``LocationSpec.location_id`` set (the location moves to the new document) and
``DocumentMetadataOverrides.from_document(old)`` (the new document starts
with the old document's metadata, but with the owner and permissions of the
changed file's source).
"""

from __future__ import annotations

import datetime
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Count
from django.db.models import Q

from documents.models import Document
from documents.plugins.base import StopConsumeTaskError
from documents.utils import compute_checksum
from sources.consumer import LocationSpec
from sources.consumer import check_borrowed_copy
from sources.consumer import is_index_only
from sources.models import DocumentLocation
from sources.ownership import share_with_source

if TYPE_CHECKING:
    from documents.data_models import ConsumableDocument

logger = logging.getLogger("paperless.sources.duplicates")


def _root(document: Document) -> Document:
    return document.root_document if document.root_document_id else document


def _best(candidates: list[Document]) -> Document | None:
    """Prefer active documents over trashed ones, then the oldest."""
    if not candidates:
        return None
    candidates.sort(key=lambda d: (d.deleted_at is not None, d.pk))
    return candidates[0]


def find_duplicate(
    *,
    size: int | None,
    sha256: str = "",
    source_hash: str = "",
) -> Document | None:
    """The document holding this content, also if it is in the trash.

    ``source_hash`` matches locations reported with the same source hash and
    size (before any download). ``sha256`` matches locations and documents,
    including documents uploaded to paperless without any location.
    """
    if not sha256 and not source_hash:
        return None
    query = Q()
    if source_hash and size is not None:
        query |= Q(size=size, source_hash=source_hash)
    if sha256:
        query |= Q(sha256=sha256)
    candidates: dict[int, Document] = {}
    if query:
        locations = DocumentLocation.global_objects.filter(query).select_related(
            "document",
            "document__root_document",
        )
        for location in locations:
            if location.document_id is None:  # pragma: no cover - FK is required
                continue
            root = _root(location.document)
            candidates[root.pk] = root
    if sha256 and not candidates:
        documents = Document.global_objects.filter(
            Q(checksum=sha256) | Q(archive_checksum=sha256),
        ).select_related("root_document")
        for document in documents:
            root = _root(document)
            candidates[root.pk] = root
    return _best(list(candidates.values()))


def store_location(
    document: Document,
    spec: LocationSpec,
    *,
    sha256: str = "",
    share: bool = True,
) -> DocumentLocation:
    """Attach the file described by ``spec`` to ``document``.

    Moves the location ``spec.location_id`` or the existing row of the same
    (drive, external ID), restoring it if it was soft-deleted; otherwise a new
    row is created. A trashed document is restored first.

    A document that gets a file of another source is shared with the people of
    that source (#179), once: not again for a file it already had. ``share``
    is off for a freshly consumed document, which starts with the owner and
    permissions of its source and may have been changed by workflows since.
    """
    document = _root(document)
    with transaction.atomic():
        if document.deleted_at is not None:
            logger.info(f"Restoring {document} from the trash: a copy of it reappeared")
            document.restore(strict=False)
        location = None
        if spec.location_id is not None:
            location = DocumentLocation.global_objects.filter(
                pk=spec.location_id,
            ).first()
        if location is None and spec.external_id:
            location = DocumentLocation.global_objects.filter(
                drive_id=spec.drive_id,
                external_id=spec.external_id,
            ).first()
        if location is None:
            location = DocumentLocation(drive_id=spec.drive_id)
        newly_attached = location.document_id != document.pk
        location.document = document
        location.drive_id = spec.drive_id
        location.external_id = spec.external_id
        location.path = spec.path
        location.file_name = ""
        location.etag = spec.etag
        location.ctag = spec.ctag
        location.size = spec.size
        location.sha256 = sha256 or location.sha256
        location.source_hash = spec.source_hash
        location.modified = spec.modified
        location.status = DocumentLocation.Status.PRESENT
        location.last_seen = datetime.datetime.now(tz=datetime.UTC)
        location.deleted_at = None
        location.save()
        if share and newly_attached:
            share_with_source(document, spec.drive_id)
    if spec.pending:
        from sources import backlog

        backlog.complete(spec.pending)
    return location


def stop_if_duplicate(input_doc: ConsumableDocument) -> None:
    """Consumer hook: attach an index-only input to an identical document.

    Raises ``StopConsumeTaskError`` after attaching, so the task ends without
    creating a document. The borrowed copy is deleted then (the consumer
    would have deleted it after a successful run).
    """
    if not is_index_only(input_doc) or input_doc.root_document_id is not None:
        return
    spec = LocationSpec.from_dict(input_doc.source_location)
    path = Path(input_doc.original_file)
    sha256 = compute_checksum(path)
    size = path.stat().st_size
    document = find_duplicate(size=size, sha256=sha256)
    if document is None:
        return
    location = store_location(document, spec, sha256=sha256)
    discard_borrowed_copy(path)
    msg = (
        f"{location} has the same content as document #{document.pk}; "
        f"attached it as another location instead of consuming it"
    )
    logger.info(msg)
    raise StopConsumeTaskError(msg)


def discard_borrowed_copy(path: Path) -> None:
    """Delete a temporary copy. Refuses anything outside the borrow roots."""
    check_borrowed_copy(path)
    path.unlink(missing_ok=True)


def multi_location_count() -> int:
    """Number of documents with more than one present location (sync status)."""
    return (
        DocumentLocation.objects.filter(status=DocumentLocation.Status.PRESENT)
        .values("document")
        .annotate(n=Count("pk"))
        .filter(n__gt=1)
        .count()
    )
