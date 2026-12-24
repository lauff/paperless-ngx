"""The backlog of files waiting to be indexed (#35).

A sync run only *records* which files have to be consumed
(:class:`~sources.models.PendingItem`); it never downloads them. The feeder
(:func:`feed`) then downloads and dispatches them a few at a time:

* **Limited concurrency.** At most ``PAPERLESS_SOURCES_CONSUME_CONCURRENCY``
  backlog files are being consumed at once, whatever the size of the
  backlog. A 1 TB initial indexing therefore never fills the Celery queue,
  the temporary directory or the source's rate limit, and files that arrive
  through the consume folder, mail or the API are not stuck behind it.
* **Resumable.** Rows are stored in the database. When a Celery worker
  starts, rows left over from an interrupted run are queued again at once
  (:func:`release_interrupted`). Rows whose consumption never reported back
  for another reason are reclaimed later (:func:`reclaim_stale`). Finished
  files are not consumed again: the sync recognizes them by their location.
* **Changes first.** Files reported by an incremental sync (a user just
  saved them) get a higher priority than the backlog of a full listing.
* **Bounded retries.** A file whose download or consumption fails is retried
  up to ``PAPERLESS_SOURCES_MAX_ATTEMPTS`` times, then marked failed instead
  of being retried forever. A new version of the file queues it again.
* **Waiting files.** A file that may have been moved from a source that can't
  be reached right now is put on hold (:func:`hold`) until that source was
  synced again, at most a day (:mod:`sources.moves`).

A consumption completes its row when the consumer stores the location
(:func:`sources.locations.store_location` calls :func:`complete`) and fails
it otherwise (the ``task_postrun`` handler in :mod:`sources.signals` calls
:func:`finished`). Rows carry a token that changes on every queue and claim,
so a late report of an outdated consumption never completes a newer change.
A consumption task first calls :func:`start`, which only succeeds once and
only for the current token. A task that was still waiting in the Celery queue
when its row was queued again therefore ends without consuming anything.

Nothing here writes to a source: files are only read through
``adapter.fetch()`` into a temporary copy (see
:meth:`sources.indexer.IndexingHandler.borrow`).
"""

from __future__ import annotations

import datetime
import logging
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.db.models import Max
from django.db.models import Min
from django.db.models import Q
from django.utils import timezone
from filelock import FileLock

from sources import conf
from sources import interrupted_tasks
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

#: A claimed row whose consumption has not started after this long is fed
#: again (the task was probably lost).
STALE_AFTER = datetime.timedelta(hours=2)
#: A started consumption is killed by Celery's hard time limit. If it has not
#: reported back this long after the limit, it is gone.
TIME_LIMIT_MARGIN = datetime.timedelta(minutes=5)
#: Restarts that may interrupt a file without using up an attempt. Bounded, so
#: a file that takes the whole container down is given up eventually.
MAX_INTERRUPTIONS = 5
#: Seconds to wait for other Celery workers to answer a ping.
PING_TIMEOUT = 3.0
#: One feeder run stops after this many seconds and queues the next one, so it
#: is never killed by the task time limit in the middle of a download.
FEED_SECONDS = 300
#: Without a finished file for this long, a drive counts as standing still.
STALLED_AFTER = datetime.timedelta(hours=1)
#: A file on hold is looked at again after this many seconds.
HOLD_SECONDS = 600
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
                # A source may not report it; it was learned by a download.
                data["sha256"] = data["sha256"] or item.spec.get("sha256", "")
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
        item.created = timezone.now()  # queued since
        item.claimed_at = None
        item.first_claimed_at = None
        item.started_at = None
        item.worker = None
        item.interruptions = None
        item.finished_at = None
        item.not_before = None
        item.waiting_for = None
        item.waiting_since = None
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


def start(token: str, worker: str = "") -> bool:
    """The consumption task begins. Returns whether it may go on.

    ``False`` means the task is outdated: its row was queued again, is gone or
    was already started by another delivery of the same task.
    """
    return bool(
        PendingItem.objects.filter(
            token=token,
            status=PendingItem.Status.PROCESSING,
            started_at__isnull=True,
        ).update(started_at=timezone.now(), worker=worker[:255]),
    )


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
    item.started_at = None
    item.worker = None
    if item.attempts >= conf.max_attempts():
        item.status = PendingItem.Status.FAILED
        # A later retry starts from scratch.
        item.first_claimed_at = None
        item.interruptions = None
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
        created=timezone.now(),  # queued since
        finished_at=None,
    )


# --------------------------------------------------------------------------
# Feeding
# --------------------------------------------------------------------------


def _lock() -> FileLock:
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / "backlog.lock"))


def _live_workers(names: set[str]) -> set[str]:
    """Which of these Celery workers are running."""
    if not names:
        return set()
    from celery import current_app

    try:
        replies = current_app.control.ping(
            destination=sorted(names),
            timeout=PING_TIMEOUT,
        )
    except Exception:
        # Unknown: leave their rows to reclaim_stale().
        logger.exception("Could not ping the other Celery workers")
        return names
    return {name for reply in replies or [] for name in reply}


def release_interrupted(worker: str) -> int:
    """A Celery worker starts: queue what earlier runs left behind again.

    Called before ``worker`` takes its first task, so whatever is recorded as
    running on it belongs to a previous run. Rows of other workers are only
    released if those no longer answer. Rows whose task has not started yet
    are released as well: their temporary copy may be gone with the old
    container, and if the task is still in the queue, :func:`start` stops it.

    The interruption does not count as an attempt, up to
    :data:`MAX_INTERRUPTIONS` times per file. Returns the number of rows.
    """
    processing = PendingItem.objects.filter(status=PendingItem.Status.PROCESSING)
    others = set(
        processing.filter(started_at__isnull=False)
        .exclude(worker__in=["", worker])
        .exclude(worker__isnull=True)
        .values_list("worker", flat=True),
    )
    gone = {worker, *(others - _live_workers(others))}
    with transaction.atomic():
        items = list(
            processing.select_for_update().filter(
                Q(started_at__isnull=True) | Q(worker__in=gone),
            ),
        )
        tokens = [item.token for item in items]
        for item in items:
            _interrupted(item)
        interrupted_tasks.close_requeued(tokens)
    return len(items)


def _interrupted(item: PendingItem) -> None:
    error = "Interrupted by a restart of the worker"
    item.interruptions = (item.interruptions or 0) + 1
    if item.interruptions > MAX_INTERRUPTIONS:
        _fail(item, error)
        return
    item.status = PendingItem.Status.PENDING
    item.attempts = max(0, item.attempts - 1)
    item.last_error = error
    item.claimed_at = None
    item.started_at = None
    item.worker = None
    item.token = new_token()
    item.save()


def _due() -> Q:
    return Q(not_before__isnull=True) | Q(not_before__lte=timezone.now())


def reclaim_stale() -> int:
    """Feed rows again whose consumption never reported back.

    The safety net behind :func:`release_interrupted` and the ``task_failure``
    handler, e.g. for a worker that died while others keep running.
    """
    now = timezone.now()
    time_limit = getattr(settings, "CELERY_TASK_TIME_LIMIT", None)
    started_limit = (
        datetime.timedelta(seconds=time_limit) + TIME_LIMIT_MARGIN
        if time_limit
        else STALE_AFTER
    )
    stale = list(
        PendingItem.objects.filter(status=PendingItem.Status.PROCESSING).filter(
            Q(started_at__isnull=True, claimed_at__lt=now - STALE_AFTER)
            | Q(started_at__lt=now - started_limit),
        ),
    )
    tokens = [item.token for item in stale]
    for item in stale:
        _fail(item, "No result from the consumer, assuming it was interrupted")
    interrupted_tasks.close_requeued(tokens)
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
            .filter(_due(), status=PendingItem.Status.PENDING, drive__active=True)
            .order_by("-priority", "pk")
            .select_related("drive", "drive__account")
            .first()
        )
        if item is None:
            return None
        item.status = PendingItem.Status.PROCESSING
        item.attempts += 1
        item.claimed_at = timezone.now()
        item.first_claimed_at = item.first_claimed_at or item.claimed_at
        item.started_at = None
        item.worker = None
        item.waiting_for = None  # set again if it still has to wait
        item.token = new_token()
        item.save(
            update_fields=[
                "waiting_for",
                "status",
                "attempts",
                "claimed_at",
                "first_claimed_at",
                "started_at",
                "worker",
                "token",
            ],
        )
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


def hold(
    item: PendingItem,
    *,
    seconds: int = HOLD_SECONDS,
    spec: LocationSpec | None = None,
    waiting_for: SourceDrive | None = None,
) -> None:
    """Back to the queue for a while, without using up an attempt.

    ``waiting_for``: the source the file may have been moved from. ``spec``
    keeps what was learned about the file, so it is not downloaded again.
    """
    now = timezone.now()
    changes: dict[str, Any] = {}
    if spec is not None:
        changes["spec"] = spec_to_json(spec)
    if waiting_for is not None:
        changes["waiting_for"] = waiting_for
        changes["waiting_since"] = item.waiting_since or now
    PendingItem.objects.filter(pk=item.pk, token=item.token).update(
        status=PendingItem.Status.PENDING,
        attempts=max(0, item.attempts - 1),
        claimed_at=None,
        not_before=now + datetime.timedelta(seconds=seconds),
        token=new_token(),
        **changes,
    )


def source_available(drive: SourceDrive) -> int:
    """``drive`` was synced: look at the files again that wait for it."""
    return PendingItem.objects.filter(
        waiting_for=drive,
        status=PendingItem.Status.PENDING,
    ).update(not_before=None)


def feed(*, limit: int | None = None) -> int:
    """Dispatch pending files while consumption slots are free.

    Returns the number of files dispatched. With asynchronous consumption
    this stops once ``PAPERLESS_SOURCES_CONSUME_CONCURRENCY`` files are in
    flight; each finished consumption feeds again. After
    :data:`FEED_SECONDS` the rest is left to a new ``feed_backlog`` task.
    """
    from sources import splitting

    if splitting.in_the_way():
        return 0
    deadline = time.monotonic() + FEED_SECONDS
    reclaim_stale()
    prune_done()
    handlers: dict[int, IndexingHandler] = {}
    down: set[int] = set()
    dispatched = 0
    while limit is None or dispatched < limit:
        if time.monotonic() >= deadline:
            from sources.tasks import feed_backlog

            feed_backlog.delay()
            break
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
    #: Nothing is being consumed because other drives use the slots.
    waiting: bool = False
    #: Seconds since the last finished file, once that is an hour or more.
    stalled_seconds: int | None = None
    #: Files (part of ``pending``) that wait for a source that can't be reached
    #: because they may have been moved from there, and the names of those.
    held: int = 0
    held_for: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "processing": self.processing,
            "failed": self.failed,
            "done_last_hour": self.done_last_hour,
            "eta_seconds": self.eta_seconds,
            "waiting": self.waiting,
            "stalled_seconds": self.stalled_seconds,
            "held": self.held,
            "held_for": list(self.held_for),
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
    on_hold = PendingItem.objects.filter(
        drive=drive,
        status=PendingItem.Status.PENDING,
        waiting_for__isnull=False,
    )
    counts["held"] = on_hold.count()
    if counts["held"]:
        counts["held_for"] = tuple(
            on_hold.order_by("waiting_for__name")
            .values_list("waiting_for__name", flat=True)
            .distinct(),
        )
    left = counts["pending"] + counts["processing"] - counts["held"]
    eta = None
    if left and counts["done_last_hour"]:
        eta = round(left * 3600 / counts["done_last_hour"])
    if not left or eta is not None:
        return Progress(**counts, eta_seconds=eta)
    if (
        drive.active
        and not counts["processing"]
        and PendingItem.objects.filter(status=PendingItem.Status.PROCESSING).exists()
    ):
        return Progress(**counts, waiting=True)
    return Progress(**counts, stalled_seconds=_stalled_seconds(drive))


def _stalled_seconds(drive: SourceDrive) -> int | None:
    """How long nothing was finished although there is work, if an hour or more.

    Counted from the last finished file or, if that was before the current
    work, from its first claim. Files nobody claimed yet count from queueing.
    """
    queued = PendingItem.objects.filter(
        drive=drive,
        status__in=[PendingItem.Status.PENDING, PendingItem.Status.PROCESSING],
        waiting_for__isnull=True,
    ).aggregate(claimed=Min("first_claimed_at"), created=Min("created"))
    since = queued["claimed"] or queued["created"]
    last_done = PendingItem.objects.filter(
        drive=drive,
        status=PendingItem.Status.DONE,
    ).aggregate(last=Max("finished_at"))["last"]
    if since is None:  # finished in the meantime
        return None
    if last_done is not None:
        since = max(since, last_done)
    idle = timezone.now() - since
    return int(idle.total_seconds()) if idle >= STALLED_AFTER else None


def has_work() -> bool:
    return PendingItem.objects.filter(
        _due(),
        status=PendingItem.Status.PENDING,
    ).exists()
