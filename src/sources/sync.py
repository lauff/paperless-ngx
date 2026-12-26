"""Sync runner: pulls changes from one drive's adapter and hands them to the
event handler.

Guarantees:

* **One run per drive at a time**, across processes (file lock below
  ``<DATA_DIR>/sources/locks``; released by the OS if a worker dies).
* **The cursor is stored only after the events it covers were processed**,
  after every page. An aborted run (throttling, crash) resumes from there.
  For full listings (``reset``) the external IDs seen so far are kept in a
  file below ``<DATA_DIR>/sources/resets``, so a listing that an adapter
  resumes (``ChangeBatch.resumed``) still ends with a correct "remove what
  was not seen" step. Without that file no file is removed at the end.
* **A resync requested while a run is in progress wins**: the cursor is
  stored with compare-and-set; when someone reset it meanwhile
  (:func:`request_full_resync`), the run stops with status ``restart`` and
  the task queues a new one.
* Result, counters, warnings and errors are recorded in ``SyncState``.
"""

from __future__ import annotations

import logging
import os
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
    from pathlib import Path

    from sources.handlers import EventHandler

logger = logging.getLogger("paperless.sources.sync")

#: Handler class override (tests). ``None`` uses ``sources.indexer.IndexingHandler``.
HANDLER_CLASS: type[EventHandler] | None = None

MAX_PAGES = 100_000


class SyncAlreadyRunning(Exception):
    """Another run for this drive holds the lock."""


class ResyncRequested(Exception):
    """The stored cursor was reset while the run was in progress."""


@dataclass
class SyncResult:
    drive_id: int
    status: str  # "ok", "skipped", "restart", "offline", "error"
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


class SeenLog:
    """External IDs listed so far by a full listing that may span runs."""

    def __init__(self, drive: SourceDrive) -> None:
        folder = conf.state_dir() / "resets"
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"drive-{drive.pk}.seen"

    def start(self) -> set[str]:
        """A new full listing: forget earlier IDs."""
        self.path.write_text("", encoding="utf-8")
        return set()

    def load(self) -> set[str] | None:
        """IDs of the listing being resumed; ``None`` if they are lost."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return None
        return {line for line in text.split("\n") if line}

    def add(self, ids: list[str]) -> None:
        if not ids:
            return
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{i}\n" for i in ids))
            fh.flush()
            os.fsync(fh.fileno())

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def get_handler(drive: SourceDrive, adapter=None) -> EventHandler:
    if HANDLER_CLASS is not None:
        return HANDLER_CLASS(drive)
    from sources.indexer import IndexingHandler

    return IndexingHandler(drive, adapter=adapter)


def _resync_marker(drive: SourceDrive) -> Path:
    folder = conf.state_dir() / "resets"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"drive-{drive.pk}.resync"


def request_full_resync(drive: SourceDrive) -> None:
    """Make the next run a full listing (e.g. after path rules changed).

    Newly included files are then indexed, and indexed files that are now
    excluded or ignored are removed from the index (never from the source).
    A run in progress notices the request at its next page and restarts.
    """
    SyncState.objects.filter(drive=drive).update(cursor=None)
    _resync_marker(drive).touch()


def full_resync_requested(drive: SourceDrive) -> bool:
    """Whether the next run is a full listing that was asked for."""
    return _resync_marker(drive).exists()


class SyncRunner:
    def __init__(self, drive: SourceDrive) -> None:
        self.drive = drive
        self._marker = _resync_marker(drive)

    def run(self, *, raise_errors: bool = False) -> SyncResult:
        """Sync the drive once.

        Returns ``status="skipped"`` if a sync is already running or documents
        with several files are still being split (#188).
        """
        from sources import splitting

        if splitting.in_the_way():
            logger.info("Not syncing %s before all documents are split", self.drive)
            return SyncResult(self.drive.pk, "skipped")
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
        self._marker.unlink(missing_ok=True)  # this run reads the reset cursor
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
        except ResyncRequested:
            logger.info(
                "Full resync of %s requested during the run, starting over",
                self.drive,
            )
            result.status = "restart"
            result.duration = time.monotonic() - started
            return result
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
        from sources import fileops

        try:
            backlog.source_available(self.drive)
            backlog.feed()
        except Exception:
            logger.exception("Feeding the backlog after syncing %s failed", self.drive)
        try:
            fileops.source_available(self.drive)
        except Exception:
            logger.exception("Could not continue the file operations of %s", self.drive)

    def _process(
        self,
        state: SyncState,
        adapter,
        handler: EventHandler,
        result: SyncResult,
    ) -> None:
        cursor = state.cursor
        seen: set[str] | None = set()
        seen_log = SeenLog(self.drive)
        reset_run = False
        for _ in range(MAX_PAGES):
            batch = adapter.changes(cursor)
            if batch.reset and not reset_run:
                reset_run = True
                result.reset = True
                handler.full_listing = True
                if batch.resumed:
                    seen = seen_log.load()
                    if seen is None:
                        logger.warning(
                            "Resuming the full listing of %s without the files "
                            "seen before; files removed from the source are "
                            "detected by the next full listing",
                            self.drive,
                        )
                else:
                    seen = seen_log.start()
            page_ids: list[str] = []
            with transaction.atomic():
                for event in batch.events:
                    outcome = handler.handle(event)
                    result.counts[outcome] += 1
                    if reset_run:
                        page_ids.append(event.item.external_id)
            if reset_run:
                seen_log.add(page_ids)
                if seen is not None:
                    seen.update(page_ids)
            cursor = batch.cursor
            if batch.has_more:
                # the page is done, persist its cursor
                self._store_cursor(state, cursor)
            else:
                break
        else:  # pragma: no cover - defensive
            msg = "Adapter returned too many pages"
            raise RuntimeError(msg)
        with transaction.atomic():
            if reset_run and seen is not None:
                removed = handler.finish_reset(seen)
                if removed:
                    result.counts["deleted"] += removed
            self._store_cursor(state, cursor)
        if reset_run:
            seen_log.clear()

    def _store_cursor(self, state: SyncState, cursor: str | None) -> None:
        """Compare-and-set, so a concurrent :func:`request_full_resync` wins
        (the marker also covers a run that started without a cursor)."""
        if self._marker.exists():
            raise ResyncRequested
        updated = SyncState.objects.filter(pk=state.pk, cursor=state.cursor).update(
            cursor=cursor,
        )
        if not updated:
            raise ResyncRequested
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
