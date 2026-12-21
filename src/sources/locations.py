"""Helpers around ``DocumentLocation``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sources.models import DocumentLocation

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from documents.models import Document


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
    """Whether the document is backed by external files (any status, also trashed)."""
    return DocumentLocation.global_objects.filter(document=document).exists()
