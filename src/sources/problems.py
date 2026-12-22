"""Failed backlog files, grouped by cause, with retry and ignore (#175).

The backlog stores why a file could not be indexed only as free text
(``PendingItem.last_error``): the message of the consumer, a parser or an
adapter. :func:`failed_items` derives a stable cause from it in the database,
so files that failed earlier are covered without a migration, and thousands
of rows can be counted, filtered and paginated cheaply.

Messages change with upstream releases. A message no pattern knows ends up in
a more general cause or in ``other``; the original text is always reported.
"""

from __future__ import annotations

from functools import reduce
from operator import or_
from typing import TYPE_CHECKING

from django.db import models
from django.db import transaction
from django.db.models import Case
from django.db.models import Count
from django.db.models import Q
from django.db.models import Value
from django.db.models import When

from sources import backlog
from sources.models import IgnoredItem
from sources.models import PendingItem

if TYPE_CHECKING:
    from collections.abc import Collection

    from django.db.models import QuerySet

    from sources.models import SourceDrive

#: Rows changed per statement (SQLite limits the number of parameters).
BATCH = 500


class Cause(models.TextChoices):
    UNSUPPORTED_TYPE = "unsupported_type"
    PASSWORD = "password"
    SERVICE_UNAVAILABLE = "service_unavailable"
    DAMAGED = "damaged"
    CONVERSION_FAILED = "conversion_failed"
    INTERRUPTED = "interrupted"
    SOURCE_ERROR = "source_error"
    PROCESSING_FAILED = "processing_failed"
    OTHER = "other"


def _mentions(*texts: str) -> Q:
    return reduce(or_, (Q(last_error__icontains=text) for text in texts))


#: Messages of the Tika and mail parsers, which use Tika and Gotenberg.
_CONVERSION = _mentions(
    "with tika server at",
    "Error while converting",
    "Error while merging email",
)

#: First match wins, so specific causes come before general ones.
_PATTERNS: tuple[tuple[Cause, Q], ...] = (
    (Cause.UNSUPPORTED_TYPE, _mentions("Unsupported mime type")),
    (
        Cause.PASSWORD,
        _mentions(
            "EncryptedPdfError",
            "PasswordError",
            "PDFPasswordIncorrect",
            "invalid password",
            "incorrect password",
        ),
    ),
    (
        Cause.SERVICE_UNAVAILABLE,
        _CONVERSION
        & _mentions(
            "Connection refused",
            "connection attempts failed",
            "Name or service not known",
            "name resolution",
            "No route to host",
            "Server disconnected",
            "502 Bad Gateway",
            "503 Service Unavailable",
        ),
    ),
    (
        Cause.DAMAGED,
        _mentions(
            "InputFileError",
            "PdfError",
            "cannot identify image file",
            "image file is truncated",
            "img2pdf conversion failed",
            "qpdf repair failed",
        ),
    ),
    (Cause.CONVERSION_FAILED, _CONVERSION),
    (
        Cause.INTERRUPTED,
        _mentions(
            "No result from the consumer",
            "SoftTimeLimitExceeded",
            "TimeLimitExceeded",
            "WorkerLostError",
        ),
    ),
    # The feeder reports download errors as "<exception class>: <message>",
    # the consumer reports "<file name>: <message>", and indexed files always
    # have an extension.
    (Cause.SOURCE_ERROR, Q(last_error__regex=r"^[A-Za-z_]+: ")),
    (
        Cause.PROCESSING_FAILED,
        _mentions(
            "Error occurred while consuming document",
            "Unexpected error while consuming document",
        ),
    ),
)


def failed_items(drive: SourceDrive) -> QuerySet[PendingItem]:
    """The failed files of ``drive``, annotated with their ``cause``."""
    return PendingItem.objects.filter(
        drive=drive,
        status=PendingItem.Status.FAILED,
    ).annotate(
        cause=Case(
            *(
                When(condition, then=Value(cause.value))
                for cause, condition in _PATTERNS
            ),
            default=Value(Cause.OTHER.value),
            output_field=models.CharField(),
        ),
    )


#: Files that may be ignored. A failed new version belongs to a document that
#: is still indexed; ignoring the file would remove that document.
IGNORABLE = Q(kind=PendingItem.Kind.NEW)


def summary(drive: SourceDrive) -> list[dict[str, str | int]]:
    """Number of failed (and ignorable) files per cause, largest first."""
    return list(
        failed_items(drive)
        .values("cause")
        .annotate(count=Count("pk"), ignorable=Count("pk", filter=IGNORABLE))
        .order_by("-count", "cause"),
    )


def select(
    drive: SourceDrive,
    *,
    ids: Collection[int] | None = None,
    cause: str | None = None,
) -> QuerySet[PendingItem]:
    """Failed files of ``drive``: the given ones, or all with ``cause``."""
    if (ids is None) == (cause is None):
        msg = "Give either ids or cause"
        raise ValueError(msg)
    items = failed_items(drive)
    return items.filter(pk__in=ids) if ids is not None else items.filter(cause=cause)


def _batches(pks: list[int]):
    for start in range(0, len(pks), BATCH):
        yield pks[start : start + BATCH]


def retry(items: QuerySet[PendingItem]) -> int:
    """Queue the failed files again with fresh attempts. Returns how many."""
    queued = 0
    with transaction.atomic():
        for pks in _batches(list(items.values_list("pk", flat=True))):
            queued += backlog.requeue(PendingItem.objects.filter(pk__in=pks))
    return queued


def ignore(items: QuerySet[PendingItem]) -> int:
    """Put failed files on the ignore list of their drive. Returns how many.

    Files that are not :data:`IGNORABLE` are left alone. Unlike ignoring an
    indexed file this needs no full listing: nothing has to leave the index.
    A sync that is running right now may queue the file once more; the feeder
    then drops it (:meth:`sources.indexer.IndexingHandler.consume_pending`).
    """
    ignored = 0
    with transaction.atomic():
        for pks in _batches(list(items.filter(IGNORABLE).values_list("pk", flat=True))):
            # Lock, and skip files that were queued again in the meantime.
            rows = [
                item
                for item in PendingItem.objects.select_for_update().filter(
                    pk__in=pks,
                    status=PendingItem.Status.FAILED,
                )
                if item.spec.get("external_id")
            ]
            IgnoredItem.objects.bulk_create(
                [
                    IgnoredItem(
                        drive_id=item.drive_id,
                        external_id=item.spec["external_id"],
                        path=item.path,
                        reason=IgnoredItem.Reason.MANUAL,
                    )
                    for item in rows
                ],
                ignore_conflicts=True,
            )
            PendingItem.objects.filter(pk__in=[item.pk for item in rows]).delete()
            ignored += len(rows)
    return ignored
