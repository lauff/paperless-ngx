"""Identical files in the target folder of a move (#187, #191).

If paperless moves a file into a folder that already has a file with the same
content, only that one remains (owner's rule), and the document of the moved
file is merged into the document of the remaining one:

* The remaining document keeps all its values and gets what it lacks: tags,
  notes, custom fields, and correspondent, document type and ASN if it has none.
* The other document goes to the trash. It has no connection to the remaining
  file, so neither emptying the trash nor the sync can affect that file.

Files that somebody put into the same folder by hand are left alone, and both
files are kept if merging would lose something: different owners or permissions,
older versions, or a remaining document that is in the trash.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import Note
from documents.permissions import get_permission_grantees
from documents.utils import compute_checksum
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceError
from sources.models import DocumentLocation

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sources.adapters import SourceAdapter
    from sources.adapters import SourceItem

logger = logging.getLogger("paperless.sources.merging")

LINK = CustomField.FieldDataType.DOCUMENTLINK


class NotIndexedYet(SourceError):
    """The identical file has no (current) document yet."""


@dataclass(frozen=True)
class Twin:
    """The identical file that stays, and its document."""

    document_id: int
    path: str


# --------------------------------------------------------------------------
# Finding
# --------------------------------------------------------------------------


def find_twin(
    document: Document,
    item: SourceItem,
    sha256: str,
    neighbors: Iterable[SourceItem],
    adapter: SourceAdapter,
) -> Twin | None:
    """The file among ``neighbors`` that ``document`` can be merged into.

    ``neighbors`` are the files in the target folder, ``item`` and ``sha256``
    describe the file to move. The content is compared with the current file.
    Raises :class:`NotIndexedYet` if the identical file has no document yet.
    """
    for other in neighbors:
        if other.path == item.path or item.size is None or other.size != item.size:
            continue
        if (
            item.source_hash
            and other.source_hash
            and item.source_hash != other.source_hash
        ):
            continue
        try:
            with adapter.fetch(other) as path:
                if compute_checksum(path) != sha256:
                    continue
        except ItemNotFound:
            continue
        twin = _document_of(other, sha256, adapter)
        if twin is not None and may_merge(document, twin):
            return Twin(twin.pk, other.path)
    return None


def _document_of(
    item: SourceItem,
    sha256: str,
    adapter: SourceAdapter,
) -> Document | None:
    """The document of an identical file; ``None`` if it is not to be used."""
    from sources.indexer import IndexingHandler

    drive = adapter.drive
    location = (
        DocumentLocation.global_objects.filter(
            Q(path=item.path) | Q(external_id=item.external_id),
            drive=drive,
        )
        .exclude(status=DocumentLocation.Status.DELETED)
        .select_related("document")
        .first()
    )
    if location is None:
        handler = IndexingHandler(drive, adapter=adapter)
        if handler.filter_reason(item) is not None:
            return None  # will never have one
    elif location.document.deleted_at is not None:
        return None
    elif location.path == item.path and location.sha256 == sha256:
        return location.document
    msg = "The same file is in the target folder already, but not indexed yet."
    raise NotIndexedYet(msg)


def is_stored(document: Document) -> bool:
    """Whether paperless has the original of ``document``, unchanged."""
    if not document.filename:
        return False
    path = Path(document.source_path)
    return path.is_file() and compute_checksum(path) == document.checksum


def find_stored_twin(document: Document, sha256: str, folder: str) -> Twin | None:
    """The document with the same file in ``folder`` of paperless' own storage."""
    others = Document.objects.filter(
        checksum=sha256,
        filename__isnull=False,
        root_document__isnull=True,
    ).exclude(filename="")
    for other in others.order_by("pk"):
        path = PurePosixPath("/") / other.filename
        if (
            str(path.parent) == folder
            and may_merge(document, other)
            and not other.versions.exists()
            and is_stored(other)
        ):
            return Twin(other.pk, str(path))
    return None


def may_merge(document: Document, twin: Document) -> bool:
    """Whether nobody loses or gains access, and no older version gets lost."""
    if document.pk == twin.pk or document.owner_id != twin.owner_id:
        return False
    if document.versions.exists():
        return False
    grants = get_permission_grantees(Document, [document.pk, twin.pk])
    return grants[document.pk] == grants[twin.pk]


def expected_twins(rows: Iterable[tuple[int, int, str, str]]) -> dict[int, str]:
    """Which planned moves will probably end in a merge, for the preview.

    ``rows``: document, drive, target folder and SHA-256. Returns the path of the
    identical file by document. Only what the index knows; the source decides.
    """
    found: dict[int, str] = {}
    rows = [row for row in rows if row[3]]
    locations = DocumentLocation.objects.filter(
        sha256__in={row[3] for row in rows},
        drive_id__in={row[1] for row in rows},
        status=DocumentLocation.Status.PRESENT,
    )
    by_content: dict[tuple[int, str], list[DocumentLocation]] = {}
    for location in locations:
        by_content.setdefault((location.drive_id, location.sha256), []).append(location)
    for document_id, drive_id, folder, sha256 in rows:
        for location in by_content.get((drive_id, sha256), ()):
            same_folder = (location.path.rpartition("/")[0] or "/") == folder
            if same_folder and location.document_id != document_id:
                found[document_id] = location.path
                break
    return found


# --------------------------------------------------------------------------
# Merging
# --------------------------------------------------------------------------


def merge_documents(keep: Document, other: Document) -> None:
    """Give ``keep`` what it lacks (inside a transaction; no workflows)."""
    _add_tags(keep, other)
    _add_notes(keep, other)
    _add_custom_fields(keep, other)
    _redirect_links(keep, other)
    _add_values(keep, other)
    _log(keep, "Merged identical document", other.pk)
    _log(other, "Merged into document", keep.pk)
    _update_index(keep.pk)


def _add_tags(keep: Document, other: Document) -> None:
    # Not through the manager: its signals would move files and start workflows.
    through = Document.tags.through
    present = set(
        through.objects.filter(document_id=keep.pk).values_list("tag_id", flat=True),
    )
    through.objects.bulk_create(
        through(document_id=keep.pk, tag_id=tag_id)
        for tag_id in through.objects.filter(document_id=other.pk).values_list(
            "tag_id",
            flat=True,
        )
        if tag_id not in present
    )


def _add_notes(keep: Document, other: Document) -> None:
    present = set(keep.notes.values_list("note", "user_id"))
    Note.objects.bulk_create(
        Note(
            document=keep,
            note=note.note,
            format=note.format,
            user_id=note.user_id,
            created=note.created,
        )
        for note in other.notes.order_by("created")
        if (note.note, note.user_id) not in present
    )


def _add_custom_fields(keep: Document, other: Document) -> None:
    present = {instance.field_id: instance for instance in keep.custom_fields.all()}
    for instance in other.custom_fields.select_related("field"):
        column = instance.get_value_field_name(instance.field.data_type)
        value = getattr(instance, column)
        own = present.get(instance.field_id)
        if own is None:
            # A field that was removed earlier may still have a hidden row.
            CustomFieldInstance.deleted_objects.filter(
                document=keep,
                field_id=instance.field_id,
            ).hard_delete()
            CustomFieldInstance.objects.bulk_create(
                [
                    CustomFieldInstance(
                        document=keep,
                        field_id=instance.field_id,
                        **{column: value},
                    ),
                ],
            )
        elif instance.field.data_type == LINK:
            links = [*(own.value_document_ids or []), *(value or [])]
            CustomFieldInstance.objects.filter(pk=own.pk).update(
                value_document_ids=_links(links, keep, other),
            )
        elif getattr(own, column) in (None, ""):
            CustomFieldInstance.objects.filter(pk=own.pk).update(**{column: value})


def _links(links: list[int], keep: Document, other: Document) -> list[int]:
    """Each once, without the merged document and the document itself."""
    return [pk for pk in dict.fromkeys(links) if pk not in {keep.pk, other.pk}]


def _redirect_links(keep: Document, other: Document) -> None:
    """Document links that point to ``other`` point to ``keep``."""
    instances = CustomFieldInstance.global_objects.filter(
        field__data_type=LINK,
        value_document_ids__isnull=False,
    ).exclude(document=other)
    for instance in instances.iterator():
        links = instance.value_document_ids or []
        if instance.document_id == keep.pk:
            redirected = _links(links, keep, other)
        elif other.pk in links:
            redirected = list(
                dict.fromkeys(keep.pk if pk == other.pk else pk for pk in links),
            )
        else:
            continue
        CustomFieldInstance.global_objects.filter(pk=instance.pk).update(
            value_document_ids=redirected,
        )


def _add_values(keep: Document, other: Document) -> None:
    changes = {
        field: getattr(other, field)
        for field in (
            "correspondent_id",
            "document_type_id",
            "archive_serial_number",
        )
        if getattr(keep, field) is None and getattr(other, field) is not None
    }
    if "archive_serial_number" in changes:  # unique
        Document.global_objects.filter(pk=other.pk).update(archive_serial_number=None)
        other.archive_serial_number = None
    Document.objects.filter(pk=keep.pk).update(modified=timezone.now(), **changes)


def _log(document: Document, what: str, other_id: int) -> None:
    if not settings.AUDIT_LOG_ENABLED:
        return
    from auditlog.models import LogEntry

    LogEntry.objects.log_create(
        instance=document,
        changes={what: ["None", other_id]},
        action=LogEntry.Action.UPDATE,
    )


def _update_index(document_id: int) -> None:
    from sources.tasks import update_index

    transaction.on_commit(lambda: update_index.delay([document_id]))


def discard(document: Document) -> None:
    """Move the merged document to the trash, without its file.

    Its location no longer has a content: a new copy of the file must not bring
    the document back (:mod:`sources.moves`).
    """
    from sources.tasks import trash_document

    DocumentLocation.global_objects.filter(document_id=document.pk).update(
        status=DocumentLocation.Status.DELETED,
        gone_at=timezone.now(),
        sha256="",
        source_hash="",
    )
    document.delete()
    transaction.on_commit(lambda: trash_document.delay(document.pk))
