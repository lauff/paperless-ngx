"""Watcher of local folders: debounce, polling fallback, queued syncs.

Most tests drive :class:`LocalWatcher` synchronously with a fake clock and a
fake ``watch`` function, so they do not depend on timing. The few tests with
real file system events only wait (with a generous timeout) for something
that must eventually happen; they never assert that something happens fast.
"""

from __future__ import annotations

import importlib
import os
import queue
import signal
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.core.management import call_command

import paperless.settings.sources as sources_settings
from sources.models import PathRule
from sources.pathrules import InvalidRule
from sources.pathrules import RuleSet
from sources.sync import lock_for
from sources.testing.factories import PathRuleFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory
from sources_local import conf
from sources_local import watcher as watcher_module
from sources_local.management.commands import sources_local_watch
from sources_local.watcher import Debouncer
from sources_local.watcher import LocalWatcher
from sources_local.watcher import WatchTarget
from sources_local.watcher import is_network_fs
from sources_local.watcher import mount_fstype

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings

TIMEOUT = 30.0  # generous: CI runners can be slow


def wait_until(predicate: Callable[[], Any], timeout: float = TIMEOUT) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result:
            return result
        if time.monotonic() > deadline:
            pytest.fail("condition not met in time")
        time.sleep(0.02)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeWatch:
    """Stands in for ``watchfiles.watch``: yields batches pushed by the test."""

    def __init__(self) -> None:
        self.calls: list[tuple[Path, dict[str, Any]]] = []
        self.queues: dict[Path, queue.Queue] = {}
        self.fail: dict[Path, BaseException] = {}

    def push(self, root: Path, *paths: Path | str) -> None:
        self.queues[root].put({(1, str(p)) for p in paths})

    def started(self, root: Path) -> int:
        return sum(1 for r, _ in self.calls if r == root)

    def __call__(self, root: Path, **kwargs: Any) -> Iterator[set]:
        self.calls.append((root, kwargs))
        q = self.queues.setdefault(root, queue.Queue())
        if root in self.fail:
            raise self.fail.pop(root)
        stop: threading.Event = kwargs["stop_event"]
        while not stop.is_set():
            try:
                batch = q.get(timeout=0.02)
            except queue.Empty:
                continue
            if isinstance(batch, BaseException):
                raise batch
            yield batch


class Harness:
    def __init__(self, tmp_path: Path, **kwargs: Any) -> None:
        self.clock = Clock()
        self.fake = FakeWatch()
        self.targets: list[tuple[int, Path, RuleSet | None]] = []
        self.queued: list[int] = []
        self.result: Any = True
        self.network: set[Path] = set()
        self.tmp_path = tmp_path
        defaults = {
            "delay": 3.0,
            "force_polling": False,
            "polling_interval": 30.0,
        }
        defaults.update(kwargs)
        self.watcher = LocalWatcher(
            clock=self.clock,
            watch=self.fake,
            queue_sync=self._queue,
            load_targets=lambda: list(self.targets),
            network_fs=lambda root: root in self.network,
            close_connections=lambda: None,
            **defaults,
        )

    def _queue(self, drive_id: int) -> Any:
        if isinstance(self.result, BaseException):
            raise self.result
        self.queued.append(drive_id)
        return self.result

    def add_drive(
        self,
        drive_id: int,
        name: str | None = None,
        rules: RuleSet | None = None,
    ) -> Path:
        root = self.tmp_path / (name or f"drive{drive_id}")
        root.mkdir(exist_ok=True)
        self.targets.append((drive_id, root, rules))
        return root

    def push_and_drain(self, root: Path, *paths: Path | str) -> None:
        """Deliver one batch and wait until the watcher has collected it."""
        self.fake.push(root, *paths)

        def collected() -> bool:
            self.watcher.drain()
            return self.fake.queues[root].empty() and self.watcher.events.empty()

        wait_until(collected)


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    h = Harness(tmp_path)
    yield h
    h.watcher.close()


# ----------------------------------------------------------------------
# mounts
# ----------------------------------------------------------------------

MOUNTS = """\
overlay / overlay rw,relatime 0 0
/dev/sda1 /data ext4 rw 0 0
//nas/share /data/smb cifs rw 0 0
nas:/export /data/nfs nfs4 rw 0 0
/dev/sdb1 /data/smb/local ext4 rw 0 0
//nas/with\\040space /mnt/with\\040space cifs rw 0 0
host:/x /data/ssh fuse.sshfs rw 0 0
"""


class TestMounts:
    @pytest.mark.parametrize(
        ("path", "fstype"),
        [
            ("/data/docs", "ext4"),
            ("/data/smb", "cifs"),
            ("/data/smb/Scans/2024", "cifs"),
            ("/data/smbx", "ext4"),
            ("/data/nfs/a", "nfs4"),
            ("/data/smb/local/x", "ext4"),
            ("/mnt/with space/x", "cifs"),
            ("/data/ssh", "fuse.sshfs"),
            ("/srv", "overlay"),
        ],
    )
    def test_longest_mount_point_wins(self, path: str, fstype: str) -> None:
        assert mount_fstype(Path(path), MOUNTS) == fstype

    def test_later_mount_shadows_earlier(self) -> None:
        mounts = MOUNTS + "//other/share /data/docs cifs rw 0 0\n"
        assert mount_fstype(Path("/data/docs/a"), mounts) == "cifs"

    @pytest.mark.parametrize(
        ("path", "network"),
        [
            ("/data/docs", False),
            ("/data/smb/x", True),
            ("/data/nfs", True),
            ("/data/ssh/y", True),
            ("/data/smb/local", False),
        ],
    )
    def test_is_network_fs(self, path: str, network: bool) -> None:  # noqa: FBT001
        assert is_network_fs(Path(path), MOUNTS) is network

    def test_no_mount_table(self) -> None:
        assert mount_fstype(Path("/data"), "") is None
        assert is_network_fs(Path("/data"), "") is False

    def test_garbage_lines_ignored(self) -> None:
        assert mount_fstype(Path("/data/x"), "nonsense\n\n/dev/a /data xfs\n") == "xfs"

    def test_reads_proc_mounts_by_default(self, tmp_path: Path) -> None:
        with mock.patch.object(
            watcher_module,
            "read_mounts",
            return_value="//s/x / cifs rw 0 0\n",
        ):
            assert is_network_fs(tmp_path)

    def test_read_mounts_without_proc(self) -> None:
        with mock.patch.object(Path, "read_text", side_effect=OSError):
            assert watcher_module.read_mounts() == ""


# ----------------------------------------------------------------------
# debouncer
# ----------------------------------------------------------------------


class FakeStat:
    def __init__(self) -> None:
        self.values: dict[Path, Any] = {}
        self.calls = 0

    def __call__(self, path: Path) -> Any:
        self.calls += 1
        return self.values.get(path)


class TestDebouncer:
    def test_ready_after_quiet_period(self) -> None:
        stat = FakeStat()
        d = Debouncer(3.0, stat=stat)
        d.add("a", [Path("/x")], now=0.0)
        assert d.ready(2.9) == []
        assert d.ready(3.0) == ["a"]
        assert "a" in d  # stays pending until done
        d.done("a")
        assert "a" not in d
        assert len(d) == 0

    def test_new_event_restarts_quiet_period(self) -> None:
        d = Debouncer(3.0, stat=FakeStat())
        d.add("a", [Path("/x")], now=0.0)
        d.add("a", [Path("/y")], now=2.0)
        assert d.ready(4.0) == []
        assert d.ready(5.0) == ["a"]

    def test_silently_growing_file_is_not_ready(self) -> None:
        stat = FakeStat()
        stat.values[Path("/x")] = (10, 1)
        d = Debouncer(3.0, stat=stat)
        d.add("a", [Path("/x")], now=0.0)
        stat.values[Path("/x")] = (20, 2)  # still being written, no event
        assert d.ready(3.0) == []
        assert d.ready(5.9) == []
        assert d.ready(6.0) == ["a"]

    def test_deleted_file_counts_as_stable(self) -> None:
        stat = FakeStat()
        d = Debouncer(1.0, stat=stat)
        d.add("a", [Path("/gone")], now=0.0)
        assert d.ready(1.0) == ["a"]

    def test_max_wait_forces_ready(self) -> None:
        stat = FakeStat()
        d = Debouncer(3.0, max_wait=10.0, stat=stat)
        for t in range(12):
            stat.values[Path("/x")] = (t, t)
            d.add("a", [Path("/x")], now=float(t))
            if t < 10:
                assert d.ready(float(t)) == []
        assert d.ready(11.0) == ["a"]

    def test_max_wait_not_below_delay(self) -> None:
        assert Debouncer(5.0, max_wait=1.0).max_wait == 5.0

    def test_keys_are_independent(self) -> None:
        d = Debouncer(3.0, stat=FakeStat())
        d.add("a", [], now=0.0)
        d.add("b", [], now=2.0)
        assert d.ready(3.0) == ["a"]
        d.done("a")
        assert d.ready(5.0) == ["b"]

    def test_postpone(self) -> None:
        d = Debouncer(1.0, stat=FakeStat())
        d.add("a", [], now=0.0)
        d.postpone("a", 10.0)
        d.postpone("unknown", 10.0)
        assert d.ready(9.0) == []
        assert d.ready(10.0) == ["a"]

    def test_tracked_files_are_capped(self) -> None:
        stat = FakeStat()
        d = Debouncer(1.0, stat=stat)
        d.max_tracked = 2
        d.add("a", [Path("/1"), Path("/2"), Path("/3")], now=0.0)
        assert stat.calls == 2
        d.add("a", [Path("/1")], now=0.5)  # already tracked: refreshed
        assert stat.calls == 3
        stat.values[Path("/3")] = (1, 1)  # untracked change does not block
        assert d.ready(1.5) == ["a"]

    def test_discard_except(self) -> None:
        d = Debouncer(1.0, stat=FakeStat())
        d.add("a", [], now=0.0)
        d.add("b", [], now=0.0)
        d.discard_except(["b"])
        assert "a" not in d
        assert "b" in d

    def test_real_signature(self, tmp_path: Path) -> None:
        path = tmp_path / "f"
        assert watcher_module.signature(path) is None
        path.write_bytes(b"abc")
        assert watcher_module.signature(path)[0] == 3


# ----------------------------------------------------------------------
# watcher with fake watch
# ----------------------------------------------------------------------


class TestWatchThreads:
    def test_one_watch_per_drive_with_events(self, harness: Harness) -> None:
        a = harness.add_drive(1)
        b = harness.add_drive(2)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(a) and harness.fake.started(b))
        for _root, kwargs in harness.fake.calls:
            assert kwargs["force_polling"] is False
            assert kwargs["recursive"] is True
            assert kwargs["raise_interrupt"] is False
            assert kwargs["ignore_permission_denied"] is True
            assert kwargs["poll_delay_ms"] == 30000

    def test_force_polling(self, tmp_path: Path) -> None:
        h = Harness(tmp_path, force_polling=True, polling_interval=7.0)
        root = h.add_drive(1)
        try:
            h.watcher.refresh()
            wait_until(lambda: h.fake.started(root))
            kwargs = h.fake.calls[0][1]
            assert kwargs["force_polling"] is True
            assert kwargs["poll_delay_ms"] == 7000
        finally:
            h.watcher.close()

    def test_network_share_is_polled(self, harness: Harness) -> None:
        local = harness.add_drive(1)
        share = harness.add_drive(2)
        harness.network.add(share)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(local) and harness.fake.started(share))
        modes = {root: kw["force_polling"] for root, kw in harness.fake.calls}
        assert modes == {local: False, share: True}

    def test_missing_folder_is_not_watched(self, harness: Harness) -> None:
        harness.targets.append((1, harness.tmp_path / "missing", None))
        harness.watcher.refresh()
        assert harness.watcher.running == {}
        (harness.tmp_path / "missing").mkdir()
        harness.watcher.refresh()
        assert 1 in harness.watcher.running

    def test_refresh_keeps_unchanged_threads(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        thread = harness.watcher.running[1].thread
        harness.watcher.refresh()
        assert harness.watcher.running[1].thread is thread
        wait_until(lambda: harness.fake.started(root))
        assert harness.fake.started(root) == 1

    def test_removed_drive_is_stopped(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        running = harness.watcher.running[1]
        harness.watcher.debouncer.add(1, [], now=0.0)
        harness.targets.clear()
        harness.watcher.refresh()
        assert harness.watcher.running == {}
        assert running.stop.is_set()
        assert not running.thread.is_alive()
        assert 1 not in harness.watcher.debouncer
        assert 1 not in harness.watcher.roots
        assert harness.fake.started(root) <= 1

    def test_changed_root_restarts(self, harness: Harness) -> None:
        harness.add_drive(1, "old")
        harness.watcher.refresh()
        old = harness.watcher.running[1]
        harness.targets.clear()
        new_root = harness.add_drive(1, "new")
        harness.watcher.refresh()
        assert old.stop.is_set()
        assert harness.watcher.running[1].target == WatchTarget(
            1,
            new_root,
            polling=False,
        )

    def test_dead_thread_is_restarted(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.fake.fail[root] = FileNotFoundError("gone")
        harness.watcher.force_polling = True  # failure while polling: no fallback
        harness.watcher.refresh()
        wait_until(lambda: not harness.watcher.running[1].thread.is_alive())
        harness.watcher.step()
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root) == 2)
        assert harness.watcher.fallback == set()


class TestEvents:
    def test_sync_queued_after_quiet_period(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root))
        harness.push_and_drain(root, root / "new.pdf")
        assert harness.watcher.step() == []
        harness.clock.advance(2.9)
        assert harness.watcher.step() == []
        harness.clock.advance(0.1)
        assert harness.watcher.step() == [1]
        assert harness.queued == [1]
        harness.clock.advance(10)
        assert harness.watcher.step() == []  # nothing new
        assert harness.queued == [1]

    def test_half_written_file_waits(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root))
        file = root / "scan.pdf"
        file.write_bytes(b"x" * 10)
        harness.push_and_drain(root, file)
        file.write_bytes(b"x" * 20)  # still growing, event not yet delivered
        harness.clock.advance(3)
        assert harness.watcher.step() == []
        harness.clock.advance(3)
        assert harness.watcher.step() == [1]

    def test_events_of_drives_are_debounced_separately(self, harness: Harness) -> None:
        a = harness.add_drive(1)
        b = harness.add_drive(2)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(a) and harness.fake.started(b))
        harness.push_and_drain(a, a / "x.pdf")
        harness.clock.advance(2)
        harness.push_and_drain(b, b / "y.pdf")
        harness.clock.advance(1)
        assert harness.watcher.step() == [1]
        harness.clock.advance(2)
        assert harness.watcher.step() == [2]

    def test_excluded_paths_are_ignored(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        rules = RuleSet.from_specs(
            [
                (PathRule.Kind.INCLUDE, "*.pdf"),
                (PathRule.Kind.EXCLUDE, "**/.*"),
                (PathRule.Kind.EXCLUDE, "**/~$*"),
                (PathRule.Kind.EXCLUDE, "Pictures/"),
            ],
        )
        root = h.add_drive(1, rules=rules)
        try:
            h.watcher.refresh()
            wait_until(lambda: h.fake.started(root))
            (root / "Docs").mkdir()
            (root / "Docs" / "notes.tmp").write_bytes(b"x")
            h.push_and_drain(
                root,
                root / ".hidden.pdf",  # excluded (hidden)
                root / "Pictures" / "a.pdf",  # excluded (folder)
                root / "Docs" / "notes.tmp",  # existing file, not included
            )
            assert 1 not in h.watcher.debouncer
            # a folder is kept, although no include rule matches it
            h.push_and_drain(root, root / "Docs")
            assert 1 in h.watcher.debouncer
            h.watcher.debouncer.done(1)
            # a deleted path could have been a folder with indexed files
            h.push_and_drain(root, root / "Old")
            assert 1 in h.watcher.debouncer
            h.watcher.debouncer.done(1)
            h.push_and_drain(root, root / "Docs" / "letter.pdf")
            assert 1 in h.watcher.debouncer
        finally:
            h.watcher.close()

    def test_event_for_root_itself_is_kept(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        rules = RuleSet.from_specs([(PathRule.Kind.EXCLUDE, "**/*")])
        root = h.add_drive(1, rules=rules)
        try:
            h.watcher.refresh()
            wait_until(lambda: h.fake.started(root))
            h.push_and_drain(root, root, "/elsewhere/x")
            assert 1 in h.watcher.debouncer
        finally:
            h.watcher.close()

    def test_events_of_unknown_drives_are_dropped(self, harness: Harness) -> None:
        harness.watcher.events.put((99, ["/x"]))
        assert harness.watcher.drain() == 1
        assert len(harness.watcher.debouncer) == 0

    def test_running_sync_postpones(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root))
        harness.push_and_drain(root, root / "a.pdf")
        harness.result = False  # lock held
        harness.clock.advance(3)
        assert harness.watcher.step() == []
        assert 1 in harness.watcher.debouncer
        harness.clock.advance(0.5)
        harness.watcher.step()
        assert harness.queued == [1]  # not retried before locked_delay
        harness.result = True
        harness.clock.advance(0.5)
        assert harness.watcher.step() == [1]
        assert 1 not in harness.watcher.debouncer

    def test_queue_error_retries_later(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root))
        harness.push_and_drain(root, root / "a.pdf")
        harness.result = RuntimeError("broker down")
        harness.clock.advance(3)
        assert harness.watcher.step() == []
        harness.result = True
        harness.clock.advance(5)
        assert harness.watcher.step() == []
        harness.clock.advance(5)
        assert harness.watcher.step() == [1]

    def test_drive_gone_drops_pending(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root))
        harness.push_and_drain(root, root / "a.pdf")
        harness.result = None
        harness.clock.advance(3)
        assert harness.watcher.step() == []
        assert 1 not in harness.watcher.debouncer


class TestFallback:
    def test_event_watch_failure_switches_to_polling(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.fake.fail[root] = OSError("OS file watch limit reached")
        harness.watcher.refresh()
        wait_until(lambda: not harness.watcher.events.empty())
        harness.watcher.step()
        assert harness.watcher.fallback == {1}
        wait_until(lambda: harness.fake.started(root) == 2)
        assert harness.fake.calls[-1][1]["force_polling"] is True
        assert harness.watcher.running[1].target.polling is True

    def test_failure_during_watch_switches_to_polling(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        harness.watcher.refresh()
        wait_until(lambda: harness.fake.started(root))
        harness.fake.queues[root].put(OSError("inotify broke"))
        wait_until(lambda: not harness.watcher.events.empty())
        harness.watcher.step()
        wait_until(lambda: harness.fake.started(root) == 2)
        assert harness.fake.calls[-1][1]["force_polling"] is True

    def test_fallback_forgotten_when_drive_removed(self, harness: Harness) -> None:
        harness.add_drive(1)
        harness.watcher.fallback.add(1)
        harness.targets.clear()
        harness.watcher.refresh()
        assert harness.watcher.fallback == set()


class TestRunLoop:
    def test_run_refreshes_and_stops(self, harness: Harness) -> None:
        root = harness.add_drive(1)
        stop = threading.Event()
        thread = threading.Thread(
            target=harness.watcher.run,
            args=(stop,),
            kwargs={"tick": 0.01},
        )
        thread.start()
        try:
            wait_until(lambda: harness.fake.started(root))
        finally:
            stop.set()
            thread.join(TIMEOUT)
        assert not thread.is_alive()
        assert harness.watcher.running == {}

    def test_run_survives_errors(self, harness: Harness) -> None:
        calls = []

        def broken() -> list:
            calls.append(1)
            if len(calls) == 1:
                msg = "database restarting"
                raise RuntimeError(msg)
            stop.set()
            return []

        harness.watcher.load_targets = broken
        harness.watcher.retry_delay = 0.0
        stop = threading.Event()
        harness.watcher.clock = time.monotonic
        harness.watcher.run(stop, tick=0.01)
        assert len(calls) == 2


# ----------------------------------------------------------------------
# real file system events
# ----------------------------------------------------------------------


class TestRealWatch:
    """With watchfiles itself: inotify and polling on a temp folder."""

    @pytest.mark.parametrize("polling", [False, True], ids=["events", "polling"])
    def test_new_file_triggers_sync(self, tmp_path: Path, polling: bool) -> None:  # noqa: FBT001
        root = tmp_path / "docs"
        root.mkdir()
        queued: list[int] = []
        watcher = LocalWatcher(
            delay=0.2,
            force_polling=polling,
            polling_interval=0.1 if polling else 30,
            queue_sync=lambda drive_id: queued.append(drive_id) or True,
            load_targets=lambda: [(7, root, None)],
            network_fs=lambda _root: False,
            close_connections=lambda: None,
        )
        stop = threading.Event()
        thread = threading.Thread(
            target=watcher.run,
            args=(stop,),
            kwargs={"tick": 0.05},
        )
        thread.start()
        try:
            wait_until(lambda: 7 in watcher.running)
            # the watcher needs a moment to set up; keep writing new files
            # until one is reported (avoids racing the watch setup)
            counter = 0

            def write_and_check() -> bool:
                nonlocal counter
                if not queued:
                    counter += 1
                    (root / f"sub{counter}").mkdir(exist_ok=True)
                    (root / f"sub{counter}" / "scan.pdf").write_bytes(b"%PDF-1.4")
                    time.sleep(0.3)
                return bool(queued)

            wait_until(write_and_check)
        finally:
            stop.set()
            thread.join(TIMEOUT)
        assert queued[0] == 7
        assert not thread.is_alive()


# ----------------------------------------------------------------------
# database and Celery glue
# ----------------------------------------------------------------------


@pytest.mark.django_db
class TestDefaults:
    def test_targets_are_active_local_drives(self, tmp_path: Path) -> None:
        local = SourceAccountFactory(adapter_type="local")
        drive = SourceDriveFactory(
            account=local,
            external_id=str(tmp_path),
            root_path="/Docs",
        )
        PathRuleFactory(drive=drive, kind=PathRule.Kind.EXCLUDE, expression="**/.*")
        SourceDriveFactory(account=local, external_id=str(tmp_path), active=False)
        SourceDriveFactory()  # other adapter type
        targets = watcher_module._default_targets()
        assert [(d, r) for d, r, _ in targets] == [(drive.pk, tmp_path / "Docs")]
        rules = targets[0][2]
        assert rules is not None
        assert not rules.is_included("/.git")

    def test_invalid_rules_mean_no_filter(self, tmp_path: Path) -> None:
        drive = SourceDriveFactory(
            account=SourceAccountFactory(adapter_type="local"),
            external_id=str(tmp_path),
        )
        with mock.patch(
            "sources.pathrules.RuleSet.from_drive",
            side_effect=InvalidRule("bad"),
        ):
            targets = watcher_module._default_targets()
        assert targets == [(drive.pk, tmp_path, None)]

    def test_queue_sync(
        self,
        settings: Settings,
        tmp_path: Path,
        django_capture_on_commit_callbacks,
    ) -> None:
        settings.SOURCES_ENABLED = True
        settings.DATA_DIR = tmp_path / "data"
        drive = SourceDriveFactory(account=SourceAccountFactory(adapter_type="local"))
        with (
            mock.patch("sources.tasks.sync_drive.apply_async") as apply_async,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert watcher_module._default_queue(drive.pk) is True
        apply_async.assert_called_once()
        assert apply_async.call_args.kwargs["args"] == (drive.pk,)

    def test_queue_sync_while_running(
        self,
        settings: Settings,
        tmp_path: Path,
    ) -> None:
        settings.SOURCES_ENABLED = True
        settings.DATA_DIR = tmp_path / "data"
        drive = SourceDriveFactory(account=SourceAccountFactory(adapter_type="local"))
        held: list[bool] = []
        release = threading.Event()

        def hold() -> None:
            with lock_for(drive):
                held.append(True)
                release.wait(TIMEOUT)

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            wait_until(lambda: held)
            with mock.patch("sources.tasks.sync_drive.apply_async") as apply_async:
                assert watcher_module._default_queue(drive.pk) is False
            apply_async.assert_not_called()
        finally:
            release.set()
            thread.join(TIMEOUT)

    def test_queue_sync_inactive_drive(self) -> None:
        drive = SourceDriveFactory(active=False)
        assert watcher_module._default_queue(drive.pk) is None
        assert watcher_module._default_queue(99999) is None


# ----------------------------------------------------------------------
# settings and command
# ----------------------------------------------------------------------


class TestConf:
    def test_defaults(self, settings: Settings) -> None:
        for name in (
            "SOURCES_LOCAL_WATCH",
            "SOURCES_LOCAL_POLLING",
            "SOURCES_LOCAL_POLLING_INTERVAL",
            "SOURCES_LOCAL_DEBOUNCE",
        ):
            if hasattr(settings, name):
                delattr(settings, name)
        assert conf.watch_enabled() is True
        assert conf.force_polling() is False
        assert conf.polling_interval() == 30.0
        assert conf.debounce() == 3.0

    def test_values_are_clamped(self, settings: Settings) -> None:
        settings.SOURCES_LOCAL_POLLING_INTERVAL = 0
        settings.SOURCES_LOCAL_DEBOUNCE = -5
        assert conf.polling_interval() == 1.0
        assert conf.debounce() == 0.0

    def test_none_means_default(self, settings: Settings) -> None:
        settings.SOURCES_LOCAL_POLLING_INTERVAL = None
        settings.SOURCES_LOCAL_DEBOUNCE = None
        assert conf.polling_interval() == 30.0
        assert conf.debounce() == 3.0

    def test_watcher_reads_settings(self, settings: Settings) -> None:
        settings.SOURCES_LOCAL_POLLING = True
        settings.SOURCES_LOCAL_POLLING_INTERVAL = 12
        settings.SOURCES_LOCAL_DEBOUNCE = 4
        watcher = LocalWatcher()
        assert watcher.force_polling is True
        assert watcher.polling_interval == 12.0
        assert watcher.delay == 4.0
        assert watcher.debouncer.delay == 4.0


class TestEnvironment:
    @pytest.fixture
    def reload_settings(self, monkeypatch: pytest.MonkeyPatch):
        def _reload():
            return importlib.reload(sources_settings)

        yield _reload
        monkeypatch.undo()
        importlib.reload(sources_settings)

    def test_defaults(self, monkeypatch: pytest.MonkeyPatch, reload_settings) -> None:
        for key in (
            "PAPERLESS_SOURCES_LOCAL_WATCH",
            "PAPERLESS_SOURCES_LOCAL_POLLING",
            "PAPERLESS_SOURCES_LOCAL_POLLING_INTERVAL",
            "PAPERLESS_SOURCES_LOCAL_DEBOUNCE",
        ):
            monkeypatch.delenv(key, raising=False)
        mod = reload_settings()
        assert mod.SOURCES_LOCAL_WATCH is True
        assert mod.SOURCES_LOCAL_POLLING is False
        assert mod.SOURCES_LOCAL_POLLING_INTERVAL == 30
        assert mod.SOURCES_LOCAL_DEBOUNCE == 3

    def test_values(self, monkeypatch: pytest.MonkeyPatch, reload_settings) -> None:
        monkeypatch.setenv("PAPERLESS_SOURCES_LOCAL_WATCH", "false")
        monkeypatch.setenv("PAPERLESS_SOURCES_LOCAL_POLLING", "true")
        monkeypatch.setenv("PAPERLESS_SOURCES_LOCAL_POLLING_INTERVAL", "120")
        monkeypatch.setenv("PAPERLESS_SOURCES_LOCAL_DEBOUNCE", "10")
        mod = reload_settings()
        assert mod.SOURCES_LOCAL_WATCH is False
        assert mod.SOURCES_LOCAL_POLLING is True
        assert mod.SOURCES_LOCAL_POLLING_INTERVAL == 120
        assert mod.SOURCES_LOCAL_DEBOUNCE == 10


class TestCommand:
    def test_exits_when_sources_disabled(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = False
        with mock.patch.object(sources_local_watch, "LocalWatcher") as cls:
            call_command("sources_local_watch")
        cls.assert_not_called()

    def test_exits_when_watch_disabled(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = True
        settings.SOURCES_LOCAL_WATCH = False
        with mock.patch.object(sources_local_watch, "LocalWatcher") as cls:
            call_command("sources_local_watch")
        cls.assert_not_called()

    def test_runs_until_stopped(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = True
        settings.SOURCES_LOCAL_WATCH = True
        stop = threading.Event()
        stop.set()
        before = signal.getsignal(signal.SIGTERM)
        with (
            mock.patch.object(sources_local_watch.Command, "stop_event", stop),
            mock.patch.object(sources_local_watch, "LocalWatcher") as cls,
        ):
            cls.return_value.delay = 3.0
            cls.return_value.polling_interval = 30.0
            cls.return_value.force_polling = True
            call_command("sources_local_watch", "--tick", "0.1")
        cls.return_value.run.assert_called_once_with(
            stop,
            tick=0.1,
            refresh_interval=60.0,
        )
        assert signal.getsignal(signal.SIGTERM) == before

    def test_signal_sets_stop(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = True
        stop = threading.Event()

        def fake_run(event: threading.Event, **_kwargs: Any) -> None:
            os.kill(os.getpid(), signal.SIGTERM)
            assert event.wait(TIMEOUT)

        with (
            mock.patch.object(sources_local_watch.Command, "stop_event", stop),
            mock.patch.object(sources_local_watch, "LocalWatcher") as cls,
        ):
            cls.return_value.delay = 3.0
            cls.return_value.polling_interval = 30.0
            cls.return_value.force_polling = False
            cls.return_value.run.side_effect = fake_run
            call_command("sources_local_watch")
        assert stop.is_set()


class TestDockerService:
    """The s6 service that runs the watcher in the Docker image."""

    base = Path(__file__).resolve().parents[3] / "docker/rootfs/etc/s6-overlay/s6-rc.d"

    def test_service_files(self) -> None:
        service = self.base / "svc-sources-watcher"
        assert (service / "type").read_text().strip() == "longrun"
        assert (service / "dependencies.d" / "init-complete").exists()
        assert (self.base / "user" / "contents.d" / "svc-sources-watcher").exists()
        run = (service / "run").read_text()
        assert "manage.py sources_local_watch" in run
        assert (service / "run").stat().st_mode & 0o111
        finish = service / "finish"
        assert "exit 125" in finish.read_text()
        assert finish.stat().st_mode & 0o111
