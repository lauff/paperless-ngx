"""Ignoring the files of many documents at once (#216), and undoing it.

The documents leave the index right away: their files go on the ignore list of
the source and the documents to the trash, exactly as a sync does it for a single
file that was ignored. That needs no listing of the source.

**No file is ever deleted by this**, in no mode of the source. Two things make
sure of that, each on its own: the documents are deleted under
:func:`~sources.on_purpose.keeps_files`, and their locations are no longer
"present", which :mod:`sources.deletion` requires. The latter lasts, so emptying
the trash later deletes nothing either.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from documents.models import Document
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import PendingItem
from sources.on_purpose import keeps_files
from sources.removal import NO_STORED_FILE

if TYPE_CHECKING:
    from collections.abc import Collection
    from collections.abc import Iterable

    from django.db.models import QuerySet

logger = logging.getLogger("paperless.sources.ignoring")

#: Documents ignored in one transaction (and one update of the search index).
BATCH_SIZE = 100


@dataclass
class Plan:
    """What ignoring a selection means."""

    #: IDs of the documents whose files can be ignored.
    documents: list[int] = field(default_factory=list)
    #: Documents without a file in a source.
    not_in_source: int = 0
    #: Documents whose file is being moved or read right now.
    busy: int = 0
    #: Documents that the user may not delete.
    not_permitted: int = 0


def _files(document_ids: Collection[int]) -> QuerySet[DocumentLocation]:
    """The files of the documents that can be ignored.

    Without documents of which paperless stores the original: they would stay in
    the index.
    """
    return DocumentLocation.objects.filter(
        document__in=Document.objects.filter(
            NO_STORED_FILE,
            pk__in=document_ids,
            root_document__isnull=True,
        ),
        status=DocumentLocation.Status.PRESENT,
    ).exclude(external_id="")


def _busy(document_ids: Collection[int]) -> set[int]:
    """Documents whose file is being moved, or read as a new version."""
    return {
        *FileOperation.objects.filter(
            document_id__in=document_ids,
            status=FileOperation.Status.RUNNING,
        ).values_list("document_id", flat=True),
        *PendingItem.objects.filter(
            document_id__in=document_ids,
            status=PendingItem.Status.PROCESSING,
        ).values_list("document_id", flat=True),
    }


def plan(document_ids: Iterable[int], *, deletable: Iterable[int]) -> Plan:
    """What can be ignored of ``document_ids``; ``deletable``: those of them that
    the user may delete."""
    ids = set(
        Document.objects.filter(
            pk__in=document_ids,
            root_document__isnull=True,
        ).values_list("pk", flat=True),
    )
    in_source = set(_files(ids).values_list("document_id", flat=True))
    permitted = in_source & set(deletable)
    busy = _busy(permitted)
    return Plan(
        documents=sorted(permitted - busy),
        not_in_source=len(ids - in_source),
        busy=len(busy),
        not_permitted=len(in_source - permitted),
    )


def ignore(
    document_ids: Collection[int],
    *,
    reason: str = IgnoredItem.Reason.MANUAL,
) -> int:
    """Ignore the files of the documents. Returns how many documents left.

    Whatever can't be ignored (any more) is left alone. Each batch is done
    completely or not at all, so this may be interrupted and repeated.
    """
    ids = sorted(set(document_ids))
    return sum(
        _ignore_batch(ids[start : start + BATCH_SIZE], reason)
        for start in range(0, len(ids), BATCH_SIZE)
    )


def _ignore_batch(ids: list[int], reason: str) -> int:
    from documents.bulk_edit import delete

    with transaction.atomic():
        # Moving a file starts with a lock on this row (sources.fileops).
        list(
            FileOperation.objects.select_for_update()
            .filter(document_id__in=ids)
            .values_list("pk", flat=True),
        )
        files = list(
            _files(ids)
            .exclude(document_id__in=_busy(ids))
            .select_for_update(of=("self",)),
        )
        if not files:
            return 0
        documents = sorted({file.document_id for file in files})
        IgnoredItem.objects.bulk_create(
            [
                IgnoredItem(
                    drive_id=file.drive_id,
                    external_id=file.external_id,
                    path=file.path,
                    reason=reason,
                )
                for file in files
            ],
            ignore_conflicts=True,
        )
        DocumentLocation.objects.filter(pk__in=[file.pk for file in files]).update(
            status=DocumentLocation.Status.DELETED,
            gone_at=timezone.now(),
        )
        PendingItem.objects.filter(document_id__in=documents).delete()
        # Upstream's bulk delete: versions, search index, client notification.
        with keeps_files():
            delete(documents)
    logger.info("Ignoring the files of %s documents from now on", len(documents))
    return len(documents)


def ignored_file(location: DocumentLocation) -> IgnoredItem | None:
    """The entry on the ignore list because of which ``location`` left the index."""
    if location.status != DocumentLocation.Status.DELETED or not location.external_id:
        return None
    return (
        IgnoredItem.objects.filter(
            drive_id=location.drive_id,
            external_id=location.external_id,
        )
        .select_related("drive")
        .first()
    )


def document_restored(document: Document) -> None:
    """``document`` left the trash (inside its transaction): so its file is
    indexed again. Otherwise the document would have no original."""
    from sources import services
    from sources import sync

    if document.root_document_id is not None:
        return
    for location in DocumentLocation.global_objects.filter(document_id=document.pk):
        item = ignored_file(location)
        if item is None:
            continue
        drive = item.drive
        services.reinclude(item)
        DocumentLocation.global_objects.filter(pk=location.pk).update(
            status=DocumentLocation.Status.PRESENT,
            gone_at=None,
        )
        # The file may have been moved, changed or deleted while it was ignored.
        # One full listing is enough for many documents.
        if not sync.full_resync_requested(drive):
            services.rules_changed(drive)
