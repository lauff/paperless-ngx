"""The backlog of files waiting to be indexed (#35).

A sync run only *records* which files have to be consumed
(:class:`~sources.models.PendingItem`); it never downloads them. The feeder
(:func:`feed`) then downloads and dispatches them a few at a time:

* **Limited concurrency.** At most ``PAPERLESS_SOURCES_CONSUME_CONCURRENCY``
  backlog files are being consumed at once, whatever the size of the
  backlog. A 1 TB initial indexing therefore never fills the Celery queue,
  the temporary directory or the source's rate limit, and files that arrive
  through the consume folder, mail or the API are not stuck behind it.
* **Resumable.** Rows are stored in the database. After a restart, pending
  rows are fed again and rows whose consumption never reported back are
  reclaimed after :data:`STALE_AFTER`. Finished files are not consumed again:
  the sync recognizes them by their location.
* **Changes first.** Files reported by an incremental sync (a user just
  saved them) get a higher priority than the backlog of a full listing.
* **Bounded retries.** A file whose download or consumption fails is retried
  up to ``PAPERLESS_SOURCES_MAX_ATTEMPTS`` times, then marked failed instead
  of being retried forever. A new version of the file queues it again.

A consumption completes its row when the consumer stores the location
(:func:`sources.duplicates.store_location` calls :func:`complete`) and fails
it otherwise (the ``task_postrun`` handler in :mod:`sources.signals` calls
:func:`finished`). Rows carry a token that changes on every queue and claim,
so a late report of an outdated consumption never completes a newer change.

Nothing here writes to a source: files are only read through
``adapter.fetch()`` into a temporary copy (see
:meth:`sources.indexer.IndexingHandler.borrow`).
"""

from __future__ import annotations

import datetime
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.db.models import Count
from django.db.models import Q
from django.utils import timezone
from filelock import FileLock

from sources import conf
from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.models import PendingItem

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from sources.consumer import LocationSpec
    from sources.indexer import IndexingHandler
    from sources.models import SourceDrive

logger = logging.getLogger("paperless.sources.backlog")

#: Priority of files reported by an incremental sync (recent changes).
PRIORITY_CHANGE = 10
#: Priority of files found by a full listing (initial indexing, rule changes).
PRIORITY_BACKLOG = 0

#: A claimed row whose consumption has not reported back after this long is
#: fed again (the worker probably died).
STALE_AFTER = datetime.timedelta(hours=2)
#: Finished rows are kept this long for the progress estimate.
KEEP_DONE = datetime.timedelta(hours=24)

#: Errors that mean "the source can't be read right now": the row goes back
#: to the queue without using up an attempt, and feeding stops for now.
SOURCE_DOWN = (SourceUnavailable, Throttled, AuthExpired)


def new_token() -> str:
    return uuid.uuid4().hex


def item_key(external_id: str, path: str) -> str:
    return external_id or f"path:{path}"


def spec_to_json(spec: LocationSpec) -> dict[str, Any]:
    data = spec.as_dict()
    if data.get("modified") is not None:
        data["modified"] = data["modified"].isoformat()
    data["pending"] = ""
    return data


def spec_from_json(data: dict[str, Any], *, token: str = "") -> LocationSpec:
    from sources.consumer import LocationSpec

    data = dict(data)
    if data.get("modified"):
        data["modified"] = datetime.datetime.fromisoformat(data["modified"])
    data["pending"] = token
    return LocationSpec.from_dict(data)


# --------------------------------------------------------------------------
# Queueing (called by the indexing handler during a sync run)
# --------------------------------------------------------------------------


FINGERPRINT = ("etag", "ctag", "source_hash", "size", "modified")


def _same_content(old: dict[str, Any], new: dict[str, Any]) -> bool:
    return all(old.get(name) == new.get(name) for name in FINGERPRINT)


def enqueue(
    drive: SourceDrive,
    spec: LocationSpec,
    *,
    kind: str = PendingItem.Kind.NEW,
    document_id: int | None = None,
    priority: int = PRIORITY_BACKLOG,
) -> PendingItem:
    """Queue a file, or update its row if it is already queued.

    The same file with the same content (reported again by a repeated full
    listing) keeps its row: a running consumption is not started twice and
    a failed file is not retried forever. New content resets the row: fresh
    token, no failed attempts.
    """
    data = spec_to_json(spec)
    key = item_key(spec.external_id, spec.path)
    with transaction.atomic():
        item = (
            PendingItem.objects.select_for_update().filter(drive=drive, key=key).first()
        )
        if (
            item is not None
            and item.status != PendingItem.Status.DONE
            and _same_content(item.spec, data)
        ):
            if item.status == PendingItem.Status.PENDING:
                item.path = spec.path
                item.spec = data
                item.kind = kind
                item.document_id = document_id
                item.priority = max(item.priority, priority)
                item.save(
                    update_fields=[
                        "path",
                        "spec",
                        "kind",
                        "document_id",
                        "priority",
                    ],
                )
            return item
        if item is None:
            item = PendingItem(drive=drive, key=key)
        item.path = spec.path
        item.spec = data
        item.kind = kind
        item.document_id = document_id
        item.priority = priority
        item.status = PendingItem.Status.PENDING
        item.attempts = 0
        item.last_error = ""
        item.token = new_token()
        item.claimed_at = None
        item.finished_at = None
        item.save()
    return item


def discard(drive: SourceDrive, external_id: str, path: str) -> int:
    """Forget a queued file (deleted or now excluded). Returns rows removed."""
    deleted, _ = (
        PendingItem.objects.filter(drive=drive, key=item_key(external_id, path))
        .exclude(status=PendingItem.Status.DONE)
        .delete()
    )
    return deleted


def discard_unseen(drive: SourceDrive, seen_external_ids: set[str]) -> int:
    """After a full listing: forget queued files that no longer exist."""
    queued = PendingItem.objects.filter(
        drive=drive,
        status__in=[PendingItem.Status.PENDING, PendingItem.Status.FAILED],
    ).values_list("pk", "key")
    gone = [pk for pk, key in queued.iterator() if key not in seen_external_ids]
    removed = 0
    for start in range(0, len(gone), 500):
        removed += PendingItem.objects.filter(
            pk__in=gone[start : start + 500],
        ).delete()[0]
    return removed


# --------------------------------------------------------------------------
# Completion (called by the consumer and the task_postrun handler)
# --------------------------------------------------------------------------


def complete(token: str) -> bool:
    """The file of this consumption is indexed. Returns whether a row matched."""
    if not token:
        return False
    return bool(
        PendingItem.objects.filter(
            token=token,
            status=PendingItem.Status.PROCESSING,
        ).update(
            status=PendingItem.Status.DONE,
            finished_at=timezone.now(),
            last_error="",
        ),
    )


def fail(token: str, error: str) -> bool:
    """The consumption ended without indexing the file.

    The row is queued again, or marked failed once it used up its attempts.
    Returns whether a row matched.
    """
    if not token:
        return False
    with transaction.atomic():
        item = (
            PendingItem.objects.select_for_update()
            .filter(token=token, status=PendingItem.Status.PROCESSING)
            .first()
        )
        if item is None:
            return False
        _fail(item, error)
    return True


def _fail(item: PendingItem, error: str) -> None:
    item.last_error = error[:2000]
    item.claimed_at = None
    if item.attempts >= conf.max_attempts():
        item.status = PendingItem.Status.FAILED
        item.finished_at = timezone.now()
        logger.warning(
            "Giving up on %s after %s attempts: %s",
            item,
            item.attempts,
            item.last_error,
        )
    else:
        item.status = PendingItem.Status.PENDING
        logger.info("Will retry %s: %s", item, item.last_error)
    item.token = new_token()
    item.save()


def finished(token: str, *, error: str = "") -> None:
    """Report the end of a consumption task (success or not).

    A row that is still processing was not completed by the consumer, so the
    file was not indexed: it counts as a failed attempt.
    """
    if not token:
        return
    fail(token, error or "Consumption finished without indexing the file")


def retry_failed(drive: SourceDrive) -> int:
    """Queue the failed files of a drive again. Returns how many."""
    return requeue(PendingItem.objects.filter(drive=drive))


def requeue(items: QuerySet[PendingItem]) -> int:
    """Queue the failed files among ``items`` again with fresh attempts."""
    return items.filter(status=PendingItem.Status.FAILED).update(
        status=PendingItem.Status.PENDING,
        attempts=0,
        token=new_token(),
        finished_at=None,
    )


# --------------------------------------------------------------------------
# Feeding
# --------------------------------------------------------------------------


def _lock() -> FileLock:
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / "backlog.lock"))


def reclaim_stale() -> int:
    """Feed rows again whose consumption never reported back."""
    limit = timezone.now() - STALE_AFTER
    stale = list(
        PendingItem.objects.filter(
            status=PendingItem.Status.PROCESSING,
            claimed_at__lt=limit,
        ),
    )
    for item in stale:
        _fail(item, "No result from the consumer, assuming it was interrupted")
    return len(stale)


def prune_done() -> int:
    limit = timezone.now() - KEEP_DONE
    return PendingItem.objects.filter(
        status=PendingItem.Status.DONE,
        finished_at__lt=limit,
    ).delete()[0]


def claim_next() -> PendingItem | None:
    """Mark the next pending row processing, if a consumption slot is free."""
    with _lock(), transaction.atomic():
        busy = PendingItem.objects.filter(
            status=PendingItem.Status.PROCESSING,
        ).count()
        if busy >= conf.consume_concurrency():
            return None
        item = (
            # of=("self",): lock the row only, not its drive and account
            # (other claims would skip every row of that drive, #153)
            PendingItem.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(status=PendingItem.Status.PENDING, drive__active=True)
            .order_by("-priority", "pk")
            .select_related("drive", "drive__account")
            .first()
        )
        if item is None:
            return None
        item.status = PendingItem.Status.PROCESSING
        item.attempts += 1
        item.claimed_at = timezone.now()
        item.token = new_token()
        item.save(update_fields=["status", "attempts", "claimed_at", "token"])
        return item


def release(item: PendingItem, error: str) -> None:
    """Back to the queue without using up an attempt (source not readable)."""
    PendingItem.objects.filter(pk=item.pk, token=item.token).update(
        status=PendingItem.Status.PENDING,
        attempts=max(0, item.attempts - 1),
        last_error=error[:2000],
        claimed_at=None,
        token=new_token(),
    )


def feed(*, limit: int | None = None) -> int:
    """Dispatch pending files while consumption slots are free.

    Returns the number of files dispatched. With asynchronous consumption
    this stops once ``PAPERLESS_SOURCES_CONSUME_CONCURRENCY`` files are in
    flight; each finished consumption feeds again.
    """
    reclaim_stale()
    prune_done()
    handlers: dict[int, IndexingHandler] = {}
    down: set[int] = set()
    dispatched = 0
    while limit is None or dispatched < limit:
        item = claim_next()
        if item is None:
            break
        if item.drive_id in down:
            release(item, item.last_error)
            break
        try:
            handler = handlers.get(item.drive_id)
            if handler is None:
                from sources.indexer import IndexingHandler

                handler = IndexingHandler(item.drive)
                handlers[item.drive_id] = handler
            handler.consume_pending(item)
        except ItemNotFound:
            # Gone since the sync; the next sync handles the deletion.
            PendingItem.objects.filter(pk=item.pk, token=item.token).delete()
            continue
        except SOURCE_DOWN as exc:
            logger.info("Source of %s not readable, pausing its backlog: %s", item, exc)
            release(item, f"{type(exc).__name__}: {exc}")
            down.add(item.drive_id)
            continue
        except Exception as exc:
            logger.exception("Could not dispatch %s", item)
            fail(item.token, f"{type(exc).__name__}: {exc}")
        dispatched += 1
    return dispatched


# --------------------------------------------------------------------------
# Progress
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Progress:
    pending: int = 0
    processing: int = 0
    failed: int = 0
    done_last_hour: int = 0
    eta_seconds: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "processing": self.processing,
            "failed": self.failed,
            "done_last_hour": self.done_last_hour,
            "eta_seconds": self.eta_seconds,
        }


def progress(drive: SourceDrive) -> Progress:
    """Backlog of one drive, with an estimate from the last hour's rate."""
    hour_ago = timezone.now() - datetime.timedelta(hours=1)
    counts = PendingItem.objects.filter(drive=drive).aggregate(
        pending=Count("pk", filter=Q(status=PendingItem.Status.PENDING)),
        processing=Count("pk", filter=Q(status=PendingItem.Status.PROCESSING)),
        failed=Count("pk", filter=Q(status=PendingItem.Status.FAILED)),
        done_last_hour=Count(
            "pk",
            filter=Q(status=PendingItem.Status.DONE, finished_at__gte=hour_ago),
        ),
    )
    left = counts["pending"] + counts["processing"]
    eta = None
    if left and counts["done_last_hour"]:
        eta = round(left * 3600 / counts["done_last_hour"])
    return Progress(**counts, eta_seconds=eta)


def has_work() -> bool:
    return PendingItem.objects.filter(status=PendingItem.Status.PENDING).exists()
