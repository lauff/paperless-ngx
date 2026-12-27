"""Finding photos among the images that are already indexed (#217).

The photo heuristic (:mod:`sources.photos`) only checks new files. This applies
its signals to indexed images, on request, and only reports: the user looks at
the result and decides which files are ignored (:mod:`sources.ignoring`).

* **Little is read.** The camera data are at the start of a file, and the words
  are counted in the text that the document already has, so there is no OCR and
  usually no complete download. The result is stored with the content it belongs
  to (:class:`~sources.models.PhotoCheck`); an image is read again only after it
  changed.
* **In the background, one file after the other**, for all sources together.
  :func:`run` stops after :data:`TIME_BUDGET` seconds, so other tasks get their
  turn, and the task queues itself again. The position is stored: after a restart
  the next periodic run continues there.
* **A source that can't be reached** or asks for a pause waits, the others go on.

Images that the user wants to keep are exempt
(:class:`~sources.models.PhotoCheckExemption`), as are re-included ones.
"""

from __future__ import annotations

import datetime
import logging
import time
from dataclasses import dataclass
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING

from django.db import models
from django.db.models import Exists
from django.db.models import F
from django.db.models import OuterRef
from django.db.models import Q
from django.utils import timezone
from filelock import FileLock
from filelock import Timeout

from sources import conf
from sources import photos
from sources.backlog import SOURCE_DOWN
from sources.models import DocumentLocation
from sources.models import PhotoCheck
from sources.models import PhotoCheckExemption
from sources.models import PhotoSearch
from sources.models import SourceDrive

if TYPE_CHECKING:
    from collections.abc import Collection

    from django.db.models import QuerySet

    from sources.adapters import SourceAdapter

logger = logging.getLogger("paperless.sources.photos")

#: Seconds one task run works before it queues itself again.
TIME_BUDGET = 60.0
#: Seconds until a source that can't be reached is tried again, at least.
PAUSE = 300.0

#: Results of :func:`run`.
FINISHED = "finished"
CONTINUE = "continue"
BUSY = "busy"


class Group(models.TextChoices):
    """How the findings are shown."""

    #: Taken with a camera, no text: photos, most likely.
    PHOTO = "photo", "Photo"
    #: Taken with a camera, with text: maybe a receipt.
    TEXT = "text", "Photo with text"
    #: Without camera data and without text, e.g. sent by a messenger.
    OTHER = "other", "Image without text"


# --------------------------------------------------------------------------
# Which images
# --------------------------------------------------------------------------


def _images() -> QuerySet[DocumentLocation]:
    """Indexed images that may be suggested."""
    exempt = PhotoCheckExemption.objects.filter(
        drive_id=OuterRef("drive_id"),
        external_id=OuterRef("external_id"),
    )
    endings = (Q(file_name__iendswith=suffix) for suffix in photos.IMAGE_SUFFIXES)
    return (
        DocumentLocation.objects.filter(
            reduce(or_, endings),
            Q(document__filename__isnull=True) | Q(document__filename=""),
            status=DocumentLocation.Status.PRESENT,
            document__deleted_at__isnull=True,
        )
        .exclude(external_id="")
        .exclude(Exists(exempt))
    )


def _current_check() -> QuerySet[PhotoCheck]:
    """The check of a location, if its file still has the same content."""
    return PhotoCheck.objects.filter(
        location=OuterRef("pk"),
        sha256=OuterRef("sha256"),
        source_hash=OuterRef("source_hash"),
        ctag=OuterRef("ctag"),
    )


def _unchecked(search: PhotoSearch) -> QuerySet[DocumentLocation]:
    return (
        _images()
        .filter(drive_id=search.drive_id, pk__gt=search.position)
        .exclude(Exists(_current_check()))
        .order_by("pk")
    )


def findings(group: str) -> QuerySet[DocumentLocation]:
    """Images of a :class:`Group`, with their ``photo_check``."""
    few_words = Q(photo_check__words__lt=photos.min_words())
    suspect = Q(photo_check__score__gte=photos.SUSPECT_SCORE)
    condition = {
        Group.PHOTO: suspect & few_words,
        Group.TEXT: suspect & ~few_words,
        # Below 0: a scan, e.g. of something written by hand
        Group.OTHER: ~suspect & few_words & Q(photo_check__score__gte=0),
    }[Group(group)]
    return (
        _images()
        .filter(Exists(_current_check()))
        .filter(condition)
        .select_related("photo_check", "drive", "document")
        .order_by("drive__name", "path", "pk")
    )


def keep(document_ids: Collection[int]) -> int:
    """Never suggest the images of these documents again."""
    images = _images().filter(document_id__in=document_ids)
    exemptions = PhotoCheckExemption.objects.bulk_create(
        [
            PhotoCheckExemption(drive_id=drive_id, external_id=external_id)
            for drive_id, external_id in images.values_list("drive_id", "external_id")
        ],
        ignore_conflicts=True,
    )
    return len(exemptions)


# --------------------------------------------------------------------------
# Searching
# --------------------------------------------------------------------------


def _open() -> QuerySet[PhotoSearch]:
    return PhotoSearch.objects.filter(
        finished_at__isnull=True,
        drive__active=True,
        drive__removal_requested_at__isnull=True,
    )


def due() -> QuerySet[PhotoSearch]:
    """Searches that can go on now."""
    return _open().filter(
        Q(not_before__isnull=True) | Q(not_before__lte=timezone.now()),
    )


def start() -> None:
    """Search all active sources. A search that is running simply goes on."""
    from sources.tasks import search_photos

    running = _open().values_list("drive_id", flat=True)
    for drive in SourceDrive.objects.filter(
        active=True,
        removal_requested_at__isnull=True,
    ).exclude(pk__in=list(running)):
        PhotoSearch.objects.update_or_create(
            drive=drive,
            defaults={
                "started_at": timezone.now(),
                "finished_at": None,
                "position": 0,
                "checked": 0,
                "failed": 0,
                "not_before": None,
            },
        )
    _open().update(not_before=None)
    search_photos.delay()


def stop() -> None:
    """End the searches. What was found so far stays."""
    PhotoSearch.objects.filter(finished_at__isnull=True).update(
        finished_at=timezone.now(),
    )


@dataclass(frozen=True)
class Progress:
    running: bool
    checked: int
    remaining: int
    failed: int
    #: Names of sources that can't be reached right now.
    waiting: list[str]
    started_at: datetime.datetime | None
    finished_at: datetime.datetime | None


def progress() -> Progress:
    searches = list(PhotoSearch.objects.select_related("drive"))
    unfinished = list(_open().select_related("drive"))
    return Progress(
        running=bool(unfinished),
        checked=sum(search.checked for search in searches),
        remaining=sum(_unchecked(search).count() for search in unfinished),
        failed=sum(search.failed for search in searches),
        waiting=sorted(
            search.drive.name for search in unfinished if search.not_before is not None
        ),
        started_at=max((search.started_at for search in searches), default=None),
        finished_at=(
            None
            if unfinished
            else max(
                (search.finished_at for search in searches if search.finished_at),
                default=None,
            )
        ),
    )


def run() -> str:
    """Work on the searches that are due, see the module description."""
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(folder / "photo-search.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return BUSY
    try:
        deadline = time.monotonic() + TIME_BUDGET
        for search in due().select_related("drive__account").order_by("started_at"):
            if not _search(search, deadline):
                return CONTINUE
        return FINISHED
    finally:
        lock.release()


def _search(search: PhotoSearch, deadline: float) -> bool:
    """Check the images of one drive. ``False`` if time ran out before."""
    # Only this search: it may be stopped, or started anew, at any time
    row = PhotoSearch.objects.filter(
        pk=search.pk,
        started_at=search.started_at,
        finished_at__isnull=True,
    )
    adapter: SourceAdapter | None = None
    while True:
        location = _unchecked(search).select_related("document").first()
        if location is None:
            row.update(finished_at=timezone.now(), not_before=None)
            return True
        if time.monotonic() >= deadline:
            return False
        try:
            if adapter is None:
                adapter = search.drive.get_adapter()
            _check(location, adapter)
        except SOURCE_DOWN as exc:
            seconds = max(PAUSE, getattr(exc, "retry_after", None) or 0)
            logger.info("Photo search in %s has to wait: %s", search.drive, exc)
            row.update(
                not_before=timezone.now() + datetime.timedelta(seconds=seconds),
            )
            return True
        except Exception as exc:
            # Gone, damaged ...: such a file must not stop the others.
            logger.info("Photo search: cannot check %s: %s", location, exc)
            changes = {"failed": F("failed") + 1}
        else:
            changes = {"checked": F("checked") + 1}
        search.position = location.pk
        if not row.update(position=location.pk, not_before=None, **changes):
            return True  # stopped


def _check(location: DocumentLocation, adapter: SourceAdapter) -> None:
    with adapter.open_stream(location.as_item()) as stream:
        score, signals = photos.signals_of_stream(location.file_name, stream)
    PhotoCheck.objects.update_or_create(
        location=location,
        defaults={
            "sha256": location.sha256,
            "source_hash": location.source_hash,
            "ctag": location.ctag,
            "score": score,
            "signals": signals,
            "words": photos.words_in(location.document.get_effective_content()),
        },
    )
