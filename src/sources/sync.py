"""Sync runner: pulls changes from one drive's adapter and hands them to the
event handler.

Guarantees:

* **One run per drive at a time**, across processes (file lock below
  ``<DATA_DIR>/sources/locks``; released by the OS if a worker dies).
* **The cursor is stored only after the events it covers were processed.**
  Incremental runs store it after every page; full listings (``reset``)
  only at the very end, because the final "remove what was not seen" step
  needs all pages. An aborted run therefore resumes from the old cursor.
* Result, counters, warnings and errors are recorded in ``SyncState``.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone
from filelock import FileLock
from filelock import Timeout

from sources import conf
from sources.exceptions import AuthExpired
from sources.exceptions import SourceError
from sources.exceptions import SourceOffline
from sources.models import DocumentLocation
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import SyncState

if TYPE_CHECKING:
    from sources.handlers import EventHandler

logger = logging.getLogger("paperless.sources.sync")

#: Handler class override (tests). ``None`` uses ``sources.indexer.IndexingHandler``.
HANDLER_CLASS: type[EventHandler] | None = None

MAX_PAGES = 100_000


class SyncAlreadyRunning(Exception):
    """Another run for this drive holds the lock."""


@dataclass
class SyncResult:
    drive_id: int
    status: str  # "ok", "skipped", "offline", "error"
    counts: Counter = field(default_factory=Counter)
    reset: bool = False
    error: str = ""
    duration: float = 0.0

    def summary(self) -> str:
        parts = ", ".join(f"{k}={v}" for k, v in sorted(self.counts.items()))
        return (
            f"drive {self.drive_id}: {self.status}"
            + (f" ({parts})" if parts else "")
            + (f" {self.error}" if self.error else "")
        )


#: ``SyncState.warnings`` entry of a run skipped because the source is offline.
OFFLINE_WARNING = "offline"


def lock_for(drive: SourceDrive) -> FileLock:
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / f"drive-{drive.pk}.lock"))


def get_handler(drive: SourceDrive, adapter=None) -> EventHandler:
    if HANDLER_CLASS is not None:
        return HANDLER_CLASS(drive)
    from sources.indexer import IndexingHandler

    return IndexingHandler(drive, adapter=adapter)


def request_full_resync(drive: SourceDrive) -> None:
    """Make the next run a full listing (e.g. after path rules changed).

    Newly included files are then indexed, and indexed files that are now
    excluded or ignored are removed from the index (never from the source).
    """
    SyncState.objects.filter(drive=drive).update(cursor=None)


class SyncRunner:
    def __init__(self, drive: SourceDrive) -> None:
        self.drive = drive

    def run(self, *, raise_errors: bool = False) -> SyncResult:
        """Sync the drive once. Returns ``status="skipped"`` if already running."""
        lock = lock_for(self.drive)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            logger.info("Sync of %s already running, skipping", self.drive)
            return SyncResult(self.drive.pk, "skipped")
        try:
            return self._run_locked(raise_errors=raise_errors)
        finally:
            lock.release()

    def _run_locked(self, *, raise_errors: bool) -> SyncResult:
        started = time.monotonic()
        state, _ = SyncState.objects.get_or_create(drive=self.drive)
        state.last_run = timezone.now()
        state.save(update_fields=["last_run"])
        result = SyncResult(self.drive.pk, "ok")
        try:
            adapter = self.drive.get_adapter()
            handler = get_handler(self.drive, adapter)
            self._process(state, adapter, handler, result)
            handler.finish()
            state.warnings = adapter.warnings()
        except SourceOffline as exc:
            # expected (PC switched off): not an error, nothing inferred
            result.status = "offline"
            logger.info("Sync of %s skipped, source offline: %s", self.drive, exc)
            state.warnings = [OFFLINE_WARNING]
            state.save(update_fields=["warnings"])
            return result
        except SourceError as exc:
            result.status = "error"
            result.error = f"{type(exc).__name__}: {exc}"
            logger.warning("Sync of %s failed: %s", self.drive, result.error)
            self._record_error(state, exc, result)
            if raise_errors:
                raise
            return result
        except Exception as exc:
            result.status = "error"
            result.error = f"{type(exc).__name__}: {exc}"
            logger.exception("Sync of %s crashed", self.drive)
            self._record_error(state, exc, result)
            raise
        state.last_success = timezone.now()
        state.last_error = ""
        state.last_counts = dict(result.counts)
        state.items_total = DocumentLocation.objects.filter(
            drive=self.drive,
            status=DocumentLocation.Status.PRESENT,
        ).count()
        state.save()
        account = self.drive.account
        if account.status != SourceAccount.Status.OK:
            account.status = SourceAccount.Status.OK
            account.status_message = ""
            account.save(update_fields=["status", "status_message"])
        result.duration = time.monotonic() - started
        logger.info("Sync finished: %s", result.summary())
        self._feed()
        return result

    def _feed(self) -> None:
        """Start consuming what this run queued (as many as slots are free)."""
        from sources import backlog

        try:
            backlog.feed()
        except Exception:
            logger.exception("Feeding the backlog after syncing %s failed", self.drive)

    def _process(
        self,
        state: SyncState,
        adapter,
        handler: EventHandler,
        result: SyncResult,
    ) -> None:
        cursor = state.cursor
        seen: set[str] = set()
        reset_run = False
        for _ in range(MAX_PAGES):
            batch = adapter.changes(cursor)
            if batch.reset and not reset_run:
                reset_run = True
                result.reset = True
                handler.full_listing = True
                seen = set()
            with transaction.atomic():
                for event in batch.events:
                    outcome = handler.handle(event)
                    result.counts[outcome] += 1
                    if reset_run:
                        seen.add(event.item.external_id)
            cursor = batch.cursor
            if not reset_run:
                # incremental: the page is done, persist its cursor
                SyncState.objects.filter(pk=state.pk).update(cursor=cursor)
                state.cursor = cursor
            if not batch.has_more:
                break
        else:  # pragma: no cover - defensive
            msg = "Adapter returned too many pages"
            raise RuntimeError(msg)
        if reset_run:
            with transaction.atomic():
                removed = handler.finish_reset(seen)
                if removed:
                    result.counts["deleted"] += removed
                SyncState.objects.filter(pk=state.pk).update(cursor=cursor)
                state.cursor = cursor

    def _record_error(
        self,
        state: SyncState,
        exc: Exception,
        result: SyncResult,
    ) -> None:
        state.last_error = result.error
        state.last_counts = dict(result.counts)
        state.save(update_fields=["last_error", "last_counts"])
        if isinstance(exc, AuthExpired):
            account = self.drive.account
            account.status = SourceAccount.Status.REAUTH_REQUIRED
            account.status_message = str(exc)
            account.save(update_fields=["status", "status_message"])


def sync_drive(drive: SourceDrive, *, raise_errors: bool = False) -> SyncResult:
    return SyncRunner(drive).run(raise_errors=raise_errors)
