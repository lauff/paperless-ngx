"""React to changes in local folders right away.

The watcher runs as its own long-lived process (management command
``sources_local_watch``). For every active local drive it watches the folder
with ``watchfiles`` (inotify on Linux) and, once the changes have settled,
queues a normal sync of that drive (:func:`sources.services.queue_sync`). It
never reads file contents and never writes to the folder: all indexing still
happens in the sync task, which compares the folder with its snapshot.

* **Debounce:** a sync is queued only after ``PAPERLESS_SOURCES_LOCAL_DEBOUNCE``
  seconds without new events *and* with unchanged size/mtime of the changed
  files, so files that are still being written are not indexed half-done.
  A folder that never settles is synced after :attr:`Debouncer.max_wait`.
* **Running syncs:** while a sync of the drive is running (its lock is held),
  the drive stays pending and is queued as soon as the run has finished, so
  changes made during a run are not lost.
* **Polling:** file system events do not work on network file systems
  (SMB/CIFS, NFS, sshfs ...). Such folders, every folder with
  ``PAPERLESS_SOURCES_LOCAL_POLLING=true``, and folders whose event watch
  fails (e.g. the inotify watch limit is reached) are polled every
  ``PAPERLESS_SOURCES_LOCAL_POLLING_INTERVAL`` seconds instead.
* **Fallback:** the periodic sync (``PAPERLESS_SOURCES_SYNC_CRON``) keeps
  running, so changes the watcher misses are picked up there.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from sources_local import conf

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from sources.pathrules import RuleSet

logger = logging.getLogger("paperless.sources.local.watch")

#: File system types without reliable change notifications.
NETWORK_FS_TYPES = frozenset(
    {
        "9p",
        "afs",
        "ceph",
        "cifs",
        "davfs",
        "fuse.davfs2",
        "fuse.glusterfs",
        "fuse.rclone",
        "fuse.s3fs",
        "fuse.sshfs",
        "glusterfs",
        "ncpfs",
        "nfs",
        "nfs4",
        "smb3",
        "smbfs",
    },
)

Signature = tuple[int, int] | None


def _unescape_mount(value: str) -> str:
    """Undo the octal escapes of ``/proc/mounts`` (``\\040`` = space)."""
    if "\\" not in value:
        return value
    out = []
    i = 0
    while i < len(value):
        if value[i] == "\\" and value[i + 1 : i + 4].isdigit():
            out.append(chr(int(value[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def read_mounts() -> str:
    try:
        return Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
    except OSError:  # not Linux
        return ""


def mount_fstype(path: Path, mounts: str | None = None) -> str | None:
    """File system type of the mount that contains ``path`` (Linux only)."""
    text = read_mounts() if mounts is None else mounts
    try:
        target = Path(os.path.realpath(path))
    except (OSError, ValueError):
        target = path
    best: tuple[int, str] | None = None
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        mount_point = Path(_unescape_mount(fields[1]))
        if target != mount_point and mount_point not in target.parents:
            continue
        depth = len(mount_point.parts)
        if best is None or depth >= best[0]:  # later entries shadow earlier ones
            best = (depth, fields[2])
    return best[1] if best else None


def is_network_fs(path: Path, mounts: str | None = None) -> bool:
    return (mount_fstype(path, mounts) or "").lower() in NETWORK_FS_TYPES


def signature(path: Path) -> Signature:
    """``(size, mtime_ns)`` of ``path``, or ``None`` if it does not exist."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


# ----------------------------------------------------------------------
# debounce
# ----------------------------------------------------------------------


@dataclass
class _Pending:
    first: float
    last: float
    signatures: dict[Path, Signature] = field(default_factory=dict)
    not_before: float = 0.0


class Debouncer:
    """Decides when changes of a key (a drive) have settled.

    Pure bookkeeping with an injected clock value, so it is tested without
    sleeping. A key is *ready* when no event arrived for ``delay`` seconds
    and every tracked file still has the size/mtime it had at its last event;
    a file that changed silently (no event, e.g. a slow writer on a polled
    share) restarts the quiet period. After ``max_wait`` seconds a key is
    ready regardless, so a constantly changing file cannot block a drive.
    """

    #: Upper bound of files whose size is tracked per key; beyond it only the
    #: quiet period counts.
    max_tracked = 1000

    def __init__(
        self,
        delay: float,
        *,
        max_wait: float = 300.0,
        stat: Callable[[Path], Signature] = signature,
    ) -> None:
        self.delay = delay
        self.max_wait = max(max_wait, delay)
        self.stat = stat
        self._pending: dict[Any, _Pending] = {}

    def __contains__(self, key: Any) -> bool:
        return key in self._pending

    def __len__(self) -> int:
        return len(self._pending)

    def add(self, key: Any, paths: Iterable[Path], now: float) -> None:
        entry = self._pending.get(key)
        if entry is None:
            entry = self._pending[key] = _Pending(first=now, last=now)
        entry.last = now
        for path in paths:
            if path in entry.signatures or len(entry.signatures) < self.max_tracked:
                entry.signatures[path] = self.stat(path)

    def ready(self, now: float) -> list[Any]:
        """Keys whose changes have settled (they stay pending until :meth:`done`)."""
        result = []
        for key, entry in self._pending.items():
            if now < entry.not_before:
                continue
            if now - entry.first >= self.max_wait:
                result.append(key)
                continue
            if now - entry.last < self.delay:
                continue
            changed = False
            for path, old in entry.signatures.items():
                current = self.stat(path)
                if current != old:
                    entry.signatures[path] = current
                    changed = True
            if changed:
                entry.last = now
                continue
            result.append(key)
        return result

    def postpone(self, key: Any, until: float) -> None:
        """Do not report ``key`` as ready before ``until``."""
        if key in self._pending:
            self._pending[key].not_before = until

    def done(self, key: Any) -> None:
        self._pending.pop(key, None)

    def discard_except(self, keys: Iterable[Any]) -> None:
        keep = set(keys)
        for key in list(self._pending):
            if key not in keep:
                del self._pending[key]


# ----------------------------------------------------------------------
# watcher
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class WatchTarget:
    drive_id: int
    root: Path
    polling: bool


@dataclass
class _Running:
    target: WatchTarget
    stop: threading.Event
    thread: threading.Thread


def _default_watch(*args: Any, **kwargs: Any):
    from watchfiles import watch

    return watch(*args, **kwargs)


def _default_queue(drive_id: int) -> bool | None:
    """Queue a sync of ``drive_id``.

    Returns ``False`` while a sync of the drive is running (try again later),
    ``None`` if the drive is gone or inactive, ``True`` once queued.
    """
    from filelock import Timeout

    from sources import services
    from sources.models import SourceDrive
    from sources.sync import lock_for

    drive = (
        SourceDrive.objects.select_related("account")
        .filter(pk=drive_id, active=True)
        .first()
    )
    if drive is None:
        return None
    lock = lock_for(drive)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return False
    lock.release()
    services.queue_sync(drive)
    return True


def _default_targets() -> list[tuple[int, Path, RuleSet | None]]:
    """``(drive id, folder, path rules)`` of all active local drives."""
    from sources.models import SourceDrive
    from sources.pathrules import InvalidRule
    from sources.pathrules import RuleSet
    from sources_local.adapter import LocalFolderAdapter

    result = []
    drives = SourceDrive.objects.select_related("account").filter(
        active=True,
        account__adapter_type=LocalFolderAdapter.type_key,
    )
    for drive in drives.prefetch_related("path_rules"):
        root = LocalFolderAdapter(drive).root
        try:
            rules: RuleSet | None = RuleSet.from_drive(drive)
        except InvalidRule:
            rules = None
        result.append((drive.pk, root, rules))
    return result


class LocalWatcher:
    """Watches all active local drives and queues debounced syncs.

    :meth:`refresh` (re)starts one watch thread per drive, :meth:`step`
    turns collected events into queued syncs. :meth:`run` calls both in a
    loop; tests call them directly with a fake clock and a fake ``watch``.
    """

    #: Delay of watchfiles' own grouping of raw events (milliseconds).
    watch_debounce_ms = 200
    #: How long to wait before retrying a failed queue call (seconds).
    retry_delay = 10.0
    #: How long to wait before checking again whether a running sync finished.
    locked_delay = 1.0

    def __init__(
        self,
        *,
        delay: float | None = None,
        max_wait: float = 300.0,
        force_polling: bool | None = None,
        polling_interval: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        watch: Callable[..., Any] = _default_watch,
        queue_sync: Callable[[int], bool | None] = _default_queue,
        load_targets: Callable[
            [],
            list[tuple[int, Path, RuleSet | None]],
        ] = _default_targets,
        network_fs: Callable[[Path], bool] = is_network_fs,
        close_connections: Callable[[], None] | None = None,
    ) -> None:
        self.delay = conf.debounce() if delay is None else delay
        self.force_polling = (
            conf.force_polling() if force_polling is None else force_polling
        )
        self.polling_interval = (
            conf.polling_interval() if polling_interval is None else polling_interval
        )
        self.clock = clock
        self.watch = watch
        self.queue_sync = queue_sync
        self.load_targets = load_targets
        self.network_fs = network_fs
        if close_connections is None:
            from django.db import close_old_connections as close_connections
        self.close_connections = close_connections
        self.debouncer = Debouncer(self.delay, max_wait=max_wait)
        self.events: queue.Queue[tuple[int, list[str] | BaseException]] = queue.Queue()
        self.running: dict[int, _Running] = {}
        self.rules: dict[int, RuleSet | None] = {}
        self.roots: dict[int, Path] = {}
        #: Drives whose event watch failed; they are polled from then on.
        self.fallback: set[int] = set()
        self._refresh_requested = False

    # -- watch threads --------------------------------------------------

    def _thread_main(self, target: WatchTarget, stop: threading.Event) -> None:
        try:
            for changes in self.watch(
                target.root,
                force_polling=target.polling,
                poll_delay_ms=int(self.polling_interval * 1000),
                debounce=self.watch_debounce_ms,
                stop_event=stop,
                recursive=True,
                ignore_permission_denied=True,
                raise_interrupt=False,
            ):
                if changes:
                    self.events.put((target.drive_id, [p for _c, p in changes]))
        except Exception as exc:
            self.events.put((target.drive_id, exc))

    def _start(self, target: WatchTarget) -> None:
        stop = threading.Event()
        thread = threading.Thread(
            target=self._thread_main,
            args=(target, stop),
            name=f"sources-local-watch-{target.drive_id}",
            daemon=True,
        )
        self.running[target.drive_id] = _Running(target, stop, thread)
        thread.start()
        logger.info(
            "Watching drive %s at %s (%s)",
            target.drive_id,
            target.root,
            f"polling every {self.polling_interval:g}s"
            if target.polling
            else "file system events",
        )

    def _stop(self, drive_id: int, *, wait: float = 5.0) -> None:
        running = self.running.pop(drive_id, None)
        if running is None:
            return
        running.stop.set()
        running.thread.join(timeout=wait)

    def close(self) -> None:
        for drive_id in list(self.running):
            self._stop(drive_id)

    def refresh(self) -> None:
        """Start, restart or stop watch threads to match the active drives."""
        self._refresh_requested = False
        wanted: dict[int, WatchTarget] = {}
        for drive_id, root, rules in self.load_targets():
            polling = (
                self.force_polling or drive_id in self.fallback or self.network_fs(root)
            )
            wanted[drive_id] = WatchTarget(drive_id, root, polling)
            self.rules[drive_id] = rules
            self.roots[drive_id] = root
        for drive_id in list(self.running):
            running = self.running[drive_id]
            if wanted.get(drive_id) != running.target or not running.thread.is_alive():
                self._stop(drive_id)
        for drive_id, target in wanted.items():
            if drive_id in self.running:
                continue
            if not target.root.is_dir():
                logger.warning(
                    "Folder %s of drive %s is not available, not watching it",
                    target.root,
                    drive_id,
                )
                continue
            self._start(target)
        for gone in set(self.rules) - set(wanted):
            self.rules.pop(gone, None)
            self.roots.pop(gone, None)
        self.fallback &= set(wanted)
        self.debouncer.discard_except(wanted)

    # -- events ---------------------------------------------------------

    def _relevant(self, drive_id: int, paths: list[str]) -> list[Path]:
        """Paths that may matter for the index.

        Dropped are paths that an exclude rule of the drive matches (e.g.
        hidden files, a photo folder) and existing regular files that the
        rules do not include (e.g. ``.tmp`` files). Anything else may be a
        folder or a deleted indexed file and is kept.
        """
        rules = self.rules.get(drive_id)
        root = self.roots.get(drive_id)
        result = []
        for raw in paths:
            path = Path(raw)
            if rules is not None and root is not None:
                try:
                    rel = "/" + path.relative_to(root).as_posix()
                except ValueError:
                    rel = None
                if rel and rel != "/.":
                    decision = rules.evaluate(rel)
                    if not decision.included and (
                        decision.rule is not None or path.is_file()
                    ):
                        continue
            result.append(path)
        return result

    def _handle_error(self, drive_id: int, exc: BaseException) -> None:
        running = self.running.get(drive_id)
        if running is not None and not running.target.polling:
            logger.warning(
                "File system events for drive %s failed (%s: %s); "
                "polling the folder instead",
                drive_id,
                type(exc).__name__,
                exc,
            )
            self.fallback.add(drive_id)
        else:
            logger.warning(
                "Watching drive %s failed (%s: %s); retrying later",
                drive_id,
                type(exc).__name__,
                exc,
            )
        if drive_id in self.fallback:
            self._refresh_requested = True

    def drain(self) -> int:
        """Move collected events into the debouncer. Returns the number of batches."""
        count = 0
        now = self.clock()
        while True:
            try:
                drive_id, payload = self.events.get_nowait()
            except queue.Empty:
                return count
            count += 1
            if isinstance(payload, BaseException):
                self._handle_error(drive_id, payload)
                continue
            if drive_id not in self.roots:
                continue
            paths = self._relevant(drive_id, payload)
            if paths:
                self.debouncer.add(drive_id, paths, now)

    def step(self) -> list[int]:
        """Process events; queue syncs of settled drives. Returns their IDs."""
        self.drain()
        if self._refresh_requested:
            self.refresh()
        queued = []
        now = self.clock()
        for drive_id in self.debouncer.ready(now):
            try:
                result = self.queue_sync(drive_id)
            except Exception:
                logger.exception("Cannot queue a sync of drive %s", drive_id)
                self.debouncer.postpone(drive_id, now + self.retry_delay)
                continue
            if result is False:  # a sync is running; queue after it
                self.debouncer.postpone(drive_id, now + self.locked_delay)
                continue
            self.debouncer.done(drive_id)
            if result:
                logger.debug("Queued a sync of drive %s after changes", drive_id)
                queued.append(drive_id)
        return queued

    def run(
        self,
        stop: threading.Event,
        *,
        tick: float = 0.5,
        refresh_interval: float = 60.0,
    ) -> None:
        """Watch until ``stop`` is set. Drives are re-read every ``refresh_interval``."""
        next_refresh = 0.0
        try:
            while not stop.is_set():
                now = self.clock()
                try:
                    if now >= next_refresh:
                        self.close_connections()
                        self.refresh()
                        next_refresh = now + refresh_interval
                    self.step()
                except Exception:  # keep watching, e.g. while the DB restarts
                    logger.exception("Watcher step failed")
                    try:
                        self.close_connections()
                    except Exception:  # pragma: no cover - DB still down
                        logger.debug("Closing DB connections failed", exc_info=True)
                    next_refresh = min(next_refresh, now + self.retry_delay)
                stop.wait(tick)
        finally:
            self.close()
