"""Sanity checks for indexed documents (#40), called by the upstream
``documents.sanity_checker``.

Indexed documents have no original in MEDIA_ROOT, so instead of the file the
links to the source are checked. Nothing is fetched from a source: checking a
whole collection must not download it. Problems in a source (file deleted,
drive inactive or unreachable) are warnings, not errors, because they are
not damage to paperless' own data.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from documents.models import Document
    from documents.sanity_checker import SanityCheckMessages


def check_indexed_original(doc: Document, messages: SanityCheckMessages) -> bool:
    """Check the source locations of an indexed document instead of its file.

    Returns ``False`` for documents with a stored original or without any
    location, which upstream checks as usual (a document without either is
    reported as missing its original).
    """
    if doc.filename:
        return False
    from sources.locations import has_locations
    from sources.models import DocumentLocation
    from sources.versions import newest_version

    if doc.root_document_id:  # the file is checked with the root document
        return has_locations(doc)
    locations = list(
        DocumentLocation.global_objects.filter(document_id=doc.pk).select_related(
            "drive",
        ),
    )
    if not locations:
        return False

    present = [
        loc for loc in locations if loc.status == DocumentLocation.Status.PRESENT
    ]
    if not present:
        messages.warning(
            doc.pk,
            "Original of document is no longer present in any source "
            f"(last known: {', '.join(str(loc) for loc in locations)}).",
        )
        return True
    if not any(loc.drive.active for loc in present):
        messages.warning(
            doc.pk,
            "Original of document is only present on inactive source drives: "
            f"{', '.join(str(loc) for loc in present)}.",
        )
    checksum = newest_version(doc).checksum
    for loc in present:
        if loc.sha256 and checksum and loc.sha256 != checksum:
            messages.warning(
                doc.pk,
                f"Source file {loc} differs from the indexed content "
                "(it is updated with the next sync).",
            )
    return True


def check_locations(messages: SanityCheckMessages) -> None:
    """Report locations whose trash state differs from their document's."""
    from sources.models import DocumentLocation

    active_in_trash = DocumentLocation.objects.filter(
        document__deleted_at__isnull=False,
    ).select_related("drive")
    for loc in active_in_trash:
        messages.warning(
            loc.document_id,
            f"Source location {loc} is active, but its document is in the trash.",
        )
    trashed_of_active = DocumentLocation.global_objects.filter(
        deleted_at__isnull=False,
        document__deleted_at__isnull=True,
    ).select_related("drive")
    for loc in trashed_of_active:
        messages.warning(
            loc.document_id,
            f"Source location {loc} is in the trash, but its document is not.",
        )
