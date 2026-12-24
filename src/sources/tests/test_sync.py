"""Sync runner, Celery tasks and beat schedule."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from paperless.settings.sources import parse_sources_beat_schedule
from sources import sync as sync_module
from sources import tasks
from sources.exceptions import AuthExpired
from sources.exceptions import SourceOffline
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.handlers import EventHandler
from sources.models import SourceAccount
from sources.models import SyncState
from sources.registry import registry
from sources.serialisers import drive_health
from sources.sync import OFFLINE_WARNING
from sources.sync import SyncRunner
from sources.sync import lock_for
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_django.fixtures import Settings

    from sources.adapters import ChangeEvent
    from sources.models import SourceDrive

pytestmark = pytest.mark.django_db


class SyncDummyAdapter(DummyAdapter):
    type_key = "dummy-sync"
    backends: dict[str, DummyBackend] = {}
    warning_list: list[str] = []
    calls: list[str | None] = []

    @property
    def backend(self) -> DummyBackend:
        return self.backends[self.drive.external_id]

    def changes(self, cursor):
        type(self).calls.append(cursor)
        return super().changes(cursor)

    def warnings(self) -> list[str]:
        return list(self.warning_list)


class RecordingHandler(EventHandler):
    events: list[ChangeEvent] = []
    resets: list[set[str]] = []
    fail_on: str | None = None
    delay: float = 0.0
    finished = 0

    def handle(self, event: ChangeEvent) -> str:
        if self.delay:
            time.sleep(self.delay)
        if type(self).fail_on and event.item.path == type(self).fail_on:
            raise RuntimeError(f"handler failed on {event.item.path}")
        type(self).events.append(event)
        return event.type.value

    def finish_reset(self, seen_external_ids: set[str]) -> int:
        type(self).resets.append(set(seen_external_ids))
        return 0

    def finish(self) -> None:
        type(self).finished += 1


@pytest.fixture(autouse=True)
def _setup(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    settings.DATA_DIR = tmp_path / "data"
    settings.SOURCES_ENABLED = True
    SyncDummyAdapter.backends = {}
    SyncDummyAdapter.warning_list = []
    SyncDummyAdapter.calls = []
    RecordingHandler.events = []
    RecordingHandler.resets = []
    RecordingHandler.fail_on = None
    RecordingHandler.delay = 0.0
    RecordingHandler.finished = 0
    monkeypatch.setattr(sync_module, "HANDLER_CLASS", RecordingHandler)
    registry.register(SyncDummyAdapter)
    yield
    registry.unregister(SyncDummyAdapter.type_key)


def make_drive(page_size: int = 1000) -> tuple[SourceDrive, DummyBackend]:
    drive = SourceDriveFactory(account__adapter_type=SyncDummyAdapter.type_key)
    backend = DummyBackend(page_size=page_size)
    SyncDummyAdapter.backends[drive.external_id] = backend
    return drive, backend


def paths(events: list[ChangeEvent]) -> list[str]:
    return [e.item.path for e in events]


class TestRunner:
    def test_first_run_is_full_listing_then_incremental(self) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")
        result = SyncRunner(drive).run()
        assert result.status == "ok"
        assert result.reset
        assert result.counts == {"created": 2}
        assert sorted(paths(RecordingHandler.events)) == ["/a.pdf", "/b.pdf"]
        assert len(RecordingHandler.resets) == 1
        assert len(RecordingHandler.resets[0]) == 2
        state = SyncState.objects.get(drive=drive)
        assert state.cursor
        assert state.last_success is not None
        assert state.last_counts == {"created": 2}
        backend.create("/c.pdf", b"c")
        RecordingHandler.events = []
        second = SyncRunner(drive).run()
        assert not second.reset
        assert paths(RecordingHandler.events) == ["/c.pdf"]
        assert RecordingHandler.finished == 2

    def test_reset_seen_set_spans_all_pages(self) -> None:
        drive, backend = make_drive(page_size=2)
        for i in range(5):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        SyncRunner(drive).run()
        assert len(RecordingHandler.resets[0]) == 5
        assert len(SyncDummyAdapter.calls) == 3

    def test_aborted_incremental_run_resumes_from_last_processed_page(self) -> None:
        drive, backend = make_drive(page_size=1)
        backend.create("/a.pdf", b"a")
        SyncRunner(drive).run()
        cursor_after_first = SyncState.objects.get(drive=drive).cursor
        backend.create("/b.pdf", b"b")
        backend.create("/c.pdf", b"c")
        RecordingHandler.events = []
        RecordingHandler.fail_on = "/c.pdf"
        with pytest.raises(RuntimeError, match="handler failed"):
            SyncRunner(drive).run()
        assert paths(RecordingHandler.events) == ["/b.pdf"]
        state = SyncState.objects.get(drive=drive)
        assert state.cursor != cursor_after_first  # page with /b.pdf is stored
        assert "handler failed" in state.last_error
        RecordingHandler.fail_on = None
        RecordingHandler.events = []
        assert SyncRunner(drive).run().status == "ok"
        assert paths(RecordingHandler.events) == ["/c.pdf"]

    def test_aborted_reset_run_resumes_with_files_seen_before(self) -> None:
        """A full listing interrupted after some pages (e.g. throttling)
        continues where it stopped and still removes only unseen files."""
        drive, backend = make_drive(page_size=1)
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")
        backend.create("/c.pdf", b"c")
        RecordingHandler.fail_on = "/b.pdf"
        with pytest.raises(RuntimeError):
            SyncRunner(drive).run()
        cursor = SyncState.objects.get(drive=drive).cursor
        assert cursor
        assert cursor.startswith("full:")  # page with /a.pdf is stored
        assert RecordingHandler.resets == []
        assert paths(RecordingHandler.events) == ["/a.pdf"]
        RecordingHandler.fail_on = None
        RecordingHandler.events = []
        SyncDummyAdapter.calls = []
        result = SyncRunner(drive).run()
        assert result.status == "ok"
        assert result.reset
        assert SyncDummyAdapter.calls[0] == cursor
        assert sorted(paths(RecordingHandler.events)) == ["/b.pdf", "/c.pdf"]
        assert len(RecordingHandler.resets) == 1
        assert len(RecordingHandler.resets[0]) == 3  # /a.pdf from the first run
        assert not (sync_module.SeenLog(drive).path.exists())

    def test_resumed_listing_without_seen_file_removes_nothing(self) -> None:
        drive, backend = make_drive(page_size=1)
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")
        RecordingHandler.fail_on = "/b.pdf"
        with pytest.raises(RuntimeError):
            SyncRunner(drive).run()
        sync_module.SeenLog(drive).clear()
        RecordingHandler.fail_on = None
        result = SyncRunner(drive).run()
        assert result.status == "ok"
        assert RecordingHandler.resets == []  # unknown what was seen: keep all
        state = SyncState.objects.get(drive=drive)
        assert state.cursor
        assert not state.cursor.startswith("full:")

    def test_new_full_listing_forgets_files_of_an_older_one(self) -> None:
        drive, backend = make_drive(page_size=1)
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")
        RecordingHandler.fail_on = "/b.pdf"
        with pytest.raises(RuntimeError):
            SyncRunner(drive).run()
        sync_module.SeenLog(drive).add(["stale-id"])
        sync_module.request_full_resync(drive)
        RecordingHandler.fail_on = None
        SyncRunner(drive).run()
        assert "stale-id" not in RecordingHandler.resets[0]
        assert len(RecordingHandler.resets[0]) == 2

    def test_resync_requested_during_run_restarts(self) -> None:
        drive, backend = make_drive(page_size=1)
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")

        class ResyncingHandler(RecordingHandler):
            def handle(self, event):
                if event.item.path == "/a.pdf":
                    # e.g. the rules were saved while the sync runs
                    sync_module.request_full_resync(self.drive)
                return super().handle(event)

        with mock.patch.object(sync_module, "HANDLER_CLASS", ResyncingHandler):
            result = SyncRunner(drive).run()
        assert result.status == "restart"
        state = SyncState.objects.get(drive=drive)
        assert state.cursor is None  # the request is not overwritten
        assert state.last_success is None
        result = SyncRunner(drive).run()
        assert result.status == "ok"
        assert len(RecordingHandler.resets) == 1

    def test_task_queues_a_new_run_after_restart(self) -> None:
        drive, _ = make_drive()
        with (
            mock.patch.object(
                SyncRunner,
                "run",
                return_value=sync_module.SyncResult(drive.pk, "restart"),
            ),
            mock.patch.object(tasks.sync_drive, "delay") as delay,
        ):
            tasks.sync_drive.apply(args=(drive.pk,))
        delay.assert_called_once_with(drive.pk)

    def test_failure_in_page_rolls_back_page_transaction(self) -> None:
        drive, backend = make_drive(page_size=10)
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")

        class WritingHandler(RecordingHandler):
            def handle(self, event):
                SyncState.objects.filter(drive=self.drive).update(items_total=99)
                return super().handle(event)

        RecordingHandler.fail_on = "/b.pdf"
        with (
            mock.patch.object(sync_module, "HANDLER_CLASS", WritingHandler),
            pytest.raises(RuntimeError),
        ):
            SyncRunner(drive).run()
        assert SyncState.objects.get(drive=drive).items_total == 0

    def test_source_unavailable_is_recorded_not_raised(self) -> None:
        drive, backend = make_drive()
        backend.available = False
        result = SyncRunner(drive).run()
        assert result.status == "error"
        assert "SourceUnavailable" in result.error
        state = SyncState.objects.get(drive=drive)
        assert "SourceUnavailable" in state.last_error
        assert state.last_success is None
        assert state.cursor is None
        with pytest.raises(SourceUnavailable):
            SyncRunner(drive).run(raise_errors=True)

    def test_offline_source_is_skipped_not_failed(self) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        SyncRunner(drive).run()
        state = SyncState.objects.get(drive=drive)
        cursor, counts, success = state.cursor, state.last_counts, state.last_success
        backend.create("/b.pdf", b"b")
        with mock.patch.object(
            SyncDummyAdapter,
            "changes",
            side_effect=SourceOffline("PC switched off"),
        ):
            result = SyncRunner(drive).run(raise_errors=True)
        assert result.status == "offline"
        assert result.error == ""
        state.refresh_from_db()
        assert state.warnings == [OFFLINE_WARNING]
        assert state.last_error == ""
        assert state.cursor == cursor
        assert state.last_counts == counts
        assert state.last_success == success
        drive = type(drive).objects.get(pk=drive.pk)
        assert drive_health(drive) == "offline"
        assert drive.account.status == SourceAccount.Status.OK
        # back online: the next run continues from the cursor and clears it
        result = SyncRunner(drive).run()
        assert result.status == "ok"
        state.refresh_from_db()
        assert state.warnings == []
        assert drive_health(type(drive).objects.get(pk=drive.pk)) == "ok"

    def test_offline_task_returns_summary(self) -> None:
        drive, _ = make_drive()
        with mock.patch.object(
            SyncDummyAdapter,
            "changes",
            side_effect=SourceOffline("off"),
        ):
            assert tasks.sync_drive(drive.pk) == f"drive {drive.pk}: offline"

    def test_auth_expired_marks_account_and_success_clears_it(self) -> None:
        drive, _backend = make_drive()
        with mock.patch.object(
            SyncDummyAdapter,
            "changes",
            side_effect=AuthExpired("token revoked"),
        ):
            SyncRunner(drive).run()
        drive.account.refresh_from_db()
        assert drive.account.status == SourceAccount.Status.REAUTH_REQUIRED
        assert drive.account.status_message == "token revoked"
        SyncRunner(drive).run()
        drive.account.refresh_from_db()
        assert drive.account.status == SourceAccount.Status.OK
        assert SyncState.objects.get(drive=drive).last_error == ""

    def test_warnings_and_totals_recorded(self) -> None:
        drive, _ = make_drive()
        SyncDummyAdapter.warning_list = ["mount is writable"]
        DocumentLocationFactory(drive=drive)
        DocumentLocationFactory(drive=drive, status="deleted")
        SyncRunner(drive).run()
        state = SyncState.objects.get(drive=drive)
        assert state.warnings == ["mount is writable"]
        assert state.items_total == 1

    def test_creates_missing_sync_state(self) -> None:
        drive, _ = make_drive()
        assert not SyncState.objects.filter(drive=drive).exists()
        SyncRunner(drive).run()
        assert SyncState.objects.filter(drive=drive).exists()

    def test_result_summary(self) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        assert SyncRunner(drive).run().summary() == f"drive {drive.pk}: ok (created=1)"


class TestLocking:
    def test_locked_drive_is_skipped(self) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        lock = lock_for(drive)
        lock.acquire()
        try:
            result = SyncRunner(drive).run()
        finally:
            lock.release()
        assert result.status == "skipped"
        assert SyncDummyAdapter.calls == []

    def test_other_drive_not_blocked(self) -> None:
        drive, _ = make_drive()
        other, _ = make_drive()
        lock = lock_for(drive)
        lock.acquire()
        try:
            assert SyncRunner(other).run().status == "ok"
        finally:
            lock.release()

    @pytest.mark.django_db(transaction=True)
    def test_two_simultaneous_triggers_run_once(self) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        RecordingHandler.delay = 0.5
        results: list[str] = []
        start = threading.Barrier(2)

        def worker() -> None:
            from django.db import connection

            start.wait()
            try:
                results.append(SyncRunner(drive).run().status)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(results) == ["ok", "skipped"]
        assert len(RecordingHandler.events) == 1


class TestTasks:
    def test_sync_drive_task(self) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        assert tasks.sync_drive(drive.pk) == f"drive {drive.pk}: ok (created=1)"

    def test_disabled(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = False
        drive, _ = make_drive()
        assert tasks.sync_drive(drive.pk) == "disabled"
        assert tasks.sync_all_drives() == 0
        assert SyncDummyAdapter.calls == []

    def test_inactive_or_missing_drive(self) -> None:
        drive, _ = make_drive()
        drive.active = False
        drive.save()
        assert "not found or inactive" in tasks.sync_drive(drive.pk)
        assert "not found or inactive" in tasks.sync_drive(999999)

    def test_source_error_returns_message(self) -> None:
        drive, backend = make_drive()
        backend.available = False
        assert "SourceUnavailable" in tasks.sync_drive(drive.pk)

    def test_throttled_retries_with_retry_after(self) -> None:
        drive, _ = make_drive()

        class RetryCalled(Exception):
            pass

        with (
            mock.patch.object(SyncDummyAdapter, "changes", side_effect=Throttled(42)),
            mock.patch.object(
                tasks.sync_drive,
                "retry",
                side_effect=RetryCalled,
            ) as retry,
            pytest.raises(RetryCalled),
        ):
            tasks.sync_drive(drive.pk)
        assert retry.call_args.kwargs["countdown"] == 42

    def test_sync_all_drives_queues_active(self) -> None:
        a, _ = make_drive()
        b, _ = make_drive()
        inactive, _ = make_drive()
        inactive.active = False
        inactive.save()
        with (
            mock.patch.object(tasks.sync_drive, "delay") as delay,
            mock.patch.object(tasks.feed_backlog, "delay") as feed,
        ):
            assert tasks.sync_all_drives() == 2
        assert sorted(c.args[0] for c in delay.call_args_list) == sorted([a.pk, b.pk])
        feed.assert_called_once_with()


class TestBeatSchedule:
    def test_disabled_when_sources_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import paperless.settings.sources as s

        monkeypatch.setattr(s, "SOURCES_ENABLED", False)
        assert parse_sources_beat_schedule("*/5 * * * *") == {}

    def test_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import paperless.settings.sources as s

        monkeypatch.setattr(s, "SOURCES_ENABLED", True)
        schedule = parse_sources_beat_schedule("*/10 2 * * mon")
        entry = schedule["Sync external sources"]
        assert entry["task"] == "sources.tasks.sync_all_drives"
        assert entry["schedule"].minute == set(range(0, 60, 10))
        assert entry["schedule"].hour == {2}
        assert entry["options"]["expires"] < 5 * 60
        assert list(parse_sources_beat_schedule("disable")) == [
            "Upload approved documents to sources",
        ]

    def test_task_names_resolve(self) -> None:
        from paperless.celery import app

        app.loader.import_default_modules()
        assert "sources.tasks.sync_all_drives" in app.tasks
        assert "sources.tasks.sync_drive" in app.tasks
