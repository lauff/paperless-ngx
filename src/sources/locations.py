"""Helpers around ``DocumentLocation``.

A document that is indexed from a source has exactly one existing location,
the file it stands for (#188). Only documents from before that change may have
more until :mod:`sources.splitting` has given every copy its own document.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING

from django.db import transaction

from sources.models import DocumentLocation

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from documents.models import Document
    from sources.consumer import LocationSpec

logger = logging.getLogger("paperless.sources.locations")


def present_locations(document: Document) -> QuerySet[DocumentLocation]:
    """Present locations on active drives, best first.

    Order: drive priority (lower first), then drive, then oldest location.
    """
    return (
        DocumentLocation.objects.filter(
            document=document,
            status=DocumentLocation.Status.PRESENT,
            drive__active=True,
        )
        .select_related("drive", "drive__account")
        .order_by("drive__priority", "drive_id", "pk")
    )


def preferred_location(document: Document) -> DocumentLocation | None:
    """The location to read the original from, or ``None``."""
    return present_locations(document).first()


def has_locations(document: Document) -> bool:
    """Whether the document is backed by external files (any status, also trashed).

    The locations of a versioned document belong to its root.
    """
    return DocumentLocation.global_objects.filter(
        document_id=document.root_document_id or document.pk,
    ).exists()


def store_location(document: Document, spec: LocationSpec) -> DocumentLocation:
    """Record that ``document`` is the file described by ``spec``.

    Updates the location ``spec.location_id`` or the row of the same
    (drive, external ID), restoring it if it was soft-deleted; otherwise a new
    row is created. A trashed document is restored first.
    """
    from sources import deletion

    document = document.root_document if document.root_document_id else document
    with transaction.atomic():
        if document.deleted_at is not None:
            logger.info("Restoring %s from the trash: its file reappeared", document)
            document.restore(strict=False)
            _update_index(document.pk)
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
        location.document = document
        location.drive_id = spec.drive_id
        location.external_id = spec.external_id
        location.path = spec.path
        location.file_name = ""
        location.etag = spec.etag
        location.ctag = spec.ctag
        location.size = spec.size
        location.sha256 = spec.sha256 or location.sha256
        location.source_hash = spec.source_hash
        location.modified = spec.modified
        location.status = DocumentLocation.Status.PRESENT
        location.gone_at = None
        location.last_seen = datetime.datetime.now(tz=datetime.UTC)
        location.deleted_at = None
        location.save()
        deletion.file_is_back(document.pk)
    if spec.pending:
        from sources import backlog

        backlog.complete(spec.pending)
    return location


def _update_index(document_id: int) -> None:
    from sources.tasks import update_index

    transaction.on_commit(lambda: update_index.delay([document_id]))
