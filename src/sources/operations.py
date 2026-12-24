"""Page and file operations on indexed documents (#51).

Rotating, deleting pages, editing PDFs, removing passwords, merging and
splitting would turn the original into a new file. Indexed documents keep
their original in the source, whose content paperless never changes, so these
operations are rejected for them with HTTP 400 before anything is queued.

The upstream operations never write to the original anyway: they write a
new file into the scratch dir and consume it (as a new version or document),
and ``delete_original`` only moves documents to the trash (see #50). The
rejection keeps the result where the user expects it: in the source.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from django.db.models import Q
from django.utils.translation import gettext as _
from rest_framework import serializers

if TYPE_CHECKING:
    from collections.abc import Iterable

#: Names of the ``documents.bulk_edit`` functions that are rejected.
BLOCKED_OPERATIONS = frozenset(
    {
        "rotate",
        "delete_pages",
        "edit_pdf",
        "remove_password",
        "merge",
        "merge_as_versions",
        "split",
    },
)


def operation_name(method: Any) -> str:
    """Name of a bulk edit operation, given as function or string."""
    return method if isinstance(method, str) else getattr(method, "__name__", "")


def is_blocked_operation(method: Any) -> bool:
    return operation_name(method) in BLOCKED_OPERATIONS


def indexed_document_ids(document_ids: Iterable[int]) -> list[int]:
    """The given documents (or their versions) whose original is in a source.

    Same rule as :func:`sources.access.is_external`: no stored original and
    at least one location (any status).
    """
    from documents.models import Document
    from sources.models import DocumentLocation

    ids = list(document_ids)
    if not ids:
        return []
    with_locations = DocumentLocation.global_objects.values("document_id")
    candidates = Document.global_objects.filter(
        Q(pk__in=ids) | Q(root_document_id__in=ids),
        Q(filename__isnull=True) | Q(filename=""),
        Q(pk__in=with_locations) | Q(root_document_id__in=with_locations),
    ).values_list("pk", "root_document_id")
    requested = set(ids)
    return sorted(
        {root if root in requested else pk for pk, root in candidates},
    )


def reject_file_operations(
    method: Any,
    document_ids: Iterable[int],
    parameters: dict[str, Any] | None = None,
) -> None:
    """Raise a validation error (HTTP 400) if ``method`` would change the
    file of an indexed document. Does nothing for other operations.

    ``parameters`` may name a further document (``root_document_id`` of
    ``merge_as_versions``), which is checked as well.
    """
    if not is_blocked_operation(method):
        return
    ids = list(document_ids)
    root_id = (parameters or {}).get("root_document_id")
    if isinstance(root_id, int) and root_id not in ids:
        ids.append(root_id)
    blocked = indexed_document_ids(ids)
    if blocked:
        raise serializers.ValidationError(
            {
                "documents": [
                    _(
                        "Documents %(ids)s are indexed from a source. "
                        "Paperless never changes the content of these files, "
                        "so this operation is not available for them.",
                    )
                    % {"ids": ", ".join(str(pk) for pk in blocked)},
                ],
            },
        )
