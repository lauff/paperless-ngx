"""Versions of a document, also of one in the trash."""

from __future__ import annotations

from documents.models import Document
from documents.versioning import versions_newest_first


def newest_version(root: Document) -> Document:
    """The version that holds the current content; ``root`` if there is none.

    Unlike upstream's helper it finds the versions of a document in the trash.
    Versions that were deleted on their own don't count.
    """
    versions = Document.global_objects.filter(root_document=root)
    if root.deleted_at is None:
        versions = versions.filter(deleted_at__isnull=True)
    else:
        versions = versions.filter(transaction_id=root.transaction_id)
    return versions_newest_first(versions).first() or root
