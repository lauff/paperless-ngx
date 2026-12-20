"""The backlog of files waiting to be indexed (#35)."""

from __future__ import annotations

import datetime
import gc
import tracemalloc
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.utils import timezone

from documents.models import Document
from sources import backlog
from sources import indexer as indexer_module
from sources import signals
from sources import tasks
from sources.consumer import LocationSpec
from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.indexer import IndexingHandler
from sources.models import DocumentLocation
from sources.models import PendingItem
from sources.registry import registry
from sources.services import add_rule
from sources.sync import SyncRunner
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings

    from sources.models import SourceDrive

pytestmark = pytest.mark.django_db

Status = PendingItem.Status


class BacklogDummyAdapter(DummyAdapter):
    type_key = "dummy-backlog"
    backends: dict[str, DummyBackend] = {}
    fetch_error: Exception | None = None
    fetched: list[str] = []

    @property
    def backend(self) -> DummyBackend:
        return self.backends[self.drive.external_id]

    def open_stream(self, item):
        if type(self).fetch_error is not None:
            raise type(self).fetch_error
        type(self).fetched.append(item.path)
        return super().open_stream(item)


def DocumentFactory(**fields) -> Document:
    import uuid

    return Document.objects.create(
        title=fields.pop("title", "doc"),
        checksum=uuid.uuid4().hex,
        mime_type="application/pdf",
        **fields,
    )


class Consumer:
    """Stands in for ``consume_file``: records dispatches, optionally
    "consumes" them at once by completing the backlog row."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, Any]] = []
        self.synchronous = False
        self.fail_with: str | None = None

    def __call__(self, input_doc, overrides) -> None:
        self.calls.append((input_doc, overrides))
        token = input_doc.source_location["pending"]
        Path(input_doc.original_file).unlink(missing_ok=True)
        if not self.synchronous:
            return
        if self.fail_with:
            backlog.finished(token, error=self.fail_with)
        else:
            assert backlog.complete(token)

    @property
    def paths(self) -> list[str]:
        return [call[0].source_location["path"] for call in self.calls]


@pytest.fixture(autouse=True)
def _setup(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    settings.DATA_DIR = tmp_path / "data"
    settings.SCRATCH_DIR = tmp_path / "scratch"
    settings.SOURCES_TMP_DIR = None
    settings.SOURCES_ENABLED = True
    settings.SOURCES_CONSUME_CONCURRENCY = 2
    settings.SOURCES_MAX_ATTEMPTS = 3
    BacklogDummyAdapter.backends = {}
    BacklogDummyAdapter.fetch_error = None
    BacklogDummyAdapter.fetched = []
    registry.register(BacklogDummyAdapter)
    yield
    registry.unregister(BacklogDummyAdapter.type_key)


@pytest.fixture
def consumer(monkeypatch: pytest.MonkeyPatch) -> Consumer:
    fake = Consumer()
    monkeypatch.setattr(indexer_module, "dispatch_consume", fake)
    return fake


def make_drive(page_size: int = 1000) -> tuple[SourceDrive, DummyBackend]:
    drive = SourceDriveFactory(account__adapter_type=BacklogDummyAdapter.type_key)
    backend = DummyBackend(page_size=page_size)
    BacklogDummyAdapter.backends[drive.external_id] = backend
    return drive, backend


def sync(drive: SourceDrive):
    result = SyncRunner(drive).run(raise_errors=True)
    assert result.status == "ok", result.error
    return result


def rows(**filters) -> list[PendingItem]:
    return list(PendingItem.objects.filter(**filters).order_by("pk"))


def statuses() -> dict[str, str]:
    return dict(PendingItem.objects.values_list("path", "status"))


def spec(drive: SourceDrive, path: str, **fields) -> LocationSpec:
    return LocationSpec(
        drive_id=drive.pk,
        path=path,
        external_id=fields.pop("external_id", path.strip("/")),
        **fields,
    )


class TestSyncQueuesWithoutDownloading:
    def test_initial_sync_downloads_only_free_slots(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(10):
            backend.create(f"/f{i}.pdf", f"content {i}".encode())

        result = sync(drive)

        assert result.counts["queued"] == 10
        assert PendingItem.objects.count() == 10
        # Consumption is asynchronous here: only two files are in flight.
        assert len(consumer.calls) == 2
        assert sorted(BacklogDummyAdapter.fetched) == sorted(consumer.paths)
        assert len(rows(status=Status.PROCESSING)) == 2
        assert len(rows(status=Status.PENDING)) == 8

    def test_feed_continues_when_consumptions_finish(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(5):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        sync(drive)
        consumer.synchronous = True
        # Slots are full until the two running consumptions report back.
        assert backlog.feed() == 0
        for item in rows(status=Status.PROCESSING):
            backlog.complete(item.token)
        assert backlog.feed() == 3
        assert set(statuses().values()) == {"done"}

    def test_borrowed_copy_carries_the_token(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        sync(drive)
        (input_doc, _) = consumer.calls[0]
        item = PendingItem.objects.get()
        assert input_doc.source_location["pending"] == item.token
        assert input_doc.source_location["path"] == "/a.pdf"
        assert str(input_doc.original_path) == f"/{drive.short_name}/a.pdf"

    def test_concurrency_setting(self, consumer: Consumer, settings: Settings) -> None:
        settings.SOURCES_CONSUME_CONCURRENCY = 5
        drive, backend = make_drive()
        for i in range(8):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        sync(drive)
        assert len(consumer.calls) == 5

    def test_filtered_files_are_never_queued(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        add_rule(drive, kind="exclude", expression="Photos/")
        backend.create("/Photos/a.pdf", b"a")
        backend.create("/movie.mp4", b"m")
        backend.create("/b.pdf", b"b")
        result = sync(drive)
        assert result.counts["queued"] == 1
        assert statuses() == {"/b.pdf": "processing"}


class TestPriority:
    def test_changes_go_before_the_backlog(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(6):
            backend.create(f"/old{i}.pdf", b"%d" % i)
        sync(drive)  # full listing, 2 in flight, 4 waiting
        backend.create("/new.pdf", b"new")
        sync(drive)  # incremental
        new = PendingItem.objects.get(path="/new.pdf")
        assert new.priority == backlog.PRIORITY_CHANGE
        assert PendingItem.objects.get(path="/old5.pdf").priority == (
            backlog.PRIORITY_BACKLOG
        )
        consumer.synchronous = True
        # finish the two in flight, then the next one claimed is the change
        for item in rows(status=Status.PROCESSING):
            backlog.complete(item.token)
        consumer.calls.clear()
        backlog.feed(limit=1)
        assert consumer.paths == ["/new.pdf"]


class TestCompletionAndFailure:
    def test_store_location_completes_the_row(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        sync(drive)
        item = PendingItem.objects.get()
        from sources.duplicates import store_location

        document = DocumentFactory()
        token_spec = backlog.spec_from_json(item.spec, token=item.token)
        store_location(document, token_spec, sha256="x")
        item.refresh_from_db()
        assert item.status == Status.DONE
        assert item.finished_at is not None
        assert DocumentLocation.objects.get().document == document

    def test_outdated_token_does_not_complete_a_newer_change(
        self,
        consumer: Consumer,
    ) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        sync(drive)
        old_token = PendingItem.objects.get().token
        backend.modify("/a.pdf", b"changed while consuming")
        sync(drive)  # re-queued with new content
        item = PendingItem.objects.get()
        assert item.token != old_token
        assert not backlog.complete(old_token)
        assert not backlog.fail(old_token, "late")

    def test_failures_retry_then_give_up(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/bad.pdf", b"bad")
        consumer.synchronous = True
        consumer.fail_with = "ConsumerError: broken PDF"
        sync(drive)
        item = PendingItem.objects.get()
        assert item.status == Status.FAILED
        assert item.attempts == 3
        assert item.last_error == "ConsumerError: broken PDF"
        assert len(consumer.calls) == 3
        # Not retried forever: further feeds and full listings leave it alone.
        assert backlog.feed() == 0
        sync(drive)
        assert PendingItem.objects.get().status == Status.FAILED
        assert len(consumer.calls) == 3

    def test_new_version_of_a_failed_file_is_queued_again(
        self,
        consumer: Consumer,
    ) -> None:
        drive, backend = make_drive()
        backend.create("/bad.pdf", b"bad")
        consumer.synchronous = True
        consumer.fail_with = "broken"
        sync(drive)
        consumer.fail_with = None
        backend.modify("/bad.pdf", b"fixed")
        sync(drive)
        item = PendingItem.objects.get()
        assert item.status == Status.DONE
        assert item.attempts == 1

    def test_retry_failed(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/bad.pdf", b"bad")
        consumer.synchronous = True
        consumer.fail_with = "broken"
        sync(drive)
        consumer.fail_with = None
        assert backlog.retry_failed(drive) == 1
        assert backlog.feed() == 1
        assert PendingItem.objects.get().status == Status.DONE

    def test_dispatch_error_counts_as_attempt(
        self,
        consumer: Consumer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        monkeypatch.setattr(
            IndexingHandler,
            "consume_pending",
            mock.Mock(side_effect=OSError("disk full")),
        )
        sync(drive)
        item = PendingItem.objects.get()
        assert item.status == Status.FAILED
        assert item.last_error == "OSError: disk full"

    def test_deleted_since_sync_is_dropped(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        BacklogDummyAdapter.fetch_error = ItemNotFound("/a.pdf")
        sync(drive)
        assert PendingItem.objects.count() == 0
        assert consumer.calls == []

    @pytest.mark.parametrize(
        "error",
        [SourceUnavailable("offline"), Throttled(retry_after=30), AuthExpired("x")],
    )
    def test_unreadable_source_pauses_without_using_attempts(
        self,
        consumer: Consumer,
        error: Exception,
    ) -> None:
        drive, backend = make_drive()
        for i in range(4):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        BacklogDummyAdapter.fetch_error = error
        sync(drive)
        assert consumer.calls == []
        assert {item.status for item in rows()} == {Status.PENDING}
        assert {item.attempts for item in rows()} == {0}
        assert rows()[0].last_error.startswith(type(error).__name__)
        BacklogDummyAdapter.fetch_error = None
        assert backlog.feed() == 2

    def test_inactive_drive_is_not_fed(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        backend.create("/b.pdf", b"b")
        backend.create("/c.pdf", b"c")
        sync(drive)
        drive.active = False
        drive.save()
        consumer.synchronous = True
        for item in rows(status=Status.PROCESSING):
            backlog.complete(item.token)
        assert backlog.feed() == 0


class TestQueueFollowsTheSource:
    def test_deleted_file_leaves_the_queue(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(4):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        sync(drive)
        backend.delete("/f3.pdf")
        result = sync(drive)
        assert "/f3.pdf" not in statuses()
        assert result.counts["skipped"] == 1

    def test_newly_excluded_file_leaves_the_queue(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(3):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        backend.create("/Later/x.pdf", b"x")
        sync(drive)
        add_rule(drive, kind="exclude", expression="Later/")
        backend.modify("/Later/x.pdf", b"touched")
        sync(drive)
        assert "/Later/x.pdf" not in statuses()

    def test_full_listing_forgets_vanished_files(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(4):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        sync(drive)
        backend.delete("/f3.pdf")
        backend.log.clear()  # the change log is gone: next run is a full listing
        from sources.sync import request_full_resync

        request_full_resync(drive)
        sync(drive)
        assert "/f3.pdf" not in statuses()
        assert len(statuses()) == 3

    def test_repeated_full_listing_does_not_restart_consumptions(
        self,
        consumer: Consumer,
    ) -> None:
        drive, backend = make_drive()
        for i in range(4):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        sync(drive)
        before = {item.path: (item.status, item.token) for item in rows()}
        from sources.sync import request_full_resync

        request_full_resync(drive)
        sync(drive)
        after = {item.path: (item.status, item.token) for item in rows()}
        assert after == before
        assert len(consumer.calls) == 2


class TestResume:
    def test_interrupted_initial_listing_resumes(self, consumer: Consumer) -> None:
        drive, backend = make_drive(page_size=3)
        for i in range(9):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        original = BacklogDummyAdapter.changes
        calls = {"n": 0}

        def crash_on_third_page(self, cursor):
            calls["n"] += 1
            if calls["n"] == 3:
                raise SourceUnavailable("connection lost")
            return original(self, cursor)

        with mock.patch.object(BacklogDummyAdapter, "changes", crash_on_third_page):
            result = SyncRunner(drive).run()
        assert result.status == "error"
        # The first two pages are queued and survive the crash.
        assert PendingItem.objects.count() == 6
        consumer.synchronous = True
        sync(drive)
        assert PendingItem.objects.count() == 9
        assert set(statuses().values()) == {"done"}
        # Every file was consumed exactly once.
        assert sorted(consumer.paths) == sorted(f"/f{i}.pdf" for i in range(9))

    def test_stale_claims_are_fed_again(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        sync(drive)
        item = PendingItem.objects.get()
        PendingItem.objects.filter(pk=item.pk).update(
            claimed_at=timezone.now() - backlog.STALE_AFTER - datetime.timedelta(1),
        )
        consumer.synchronous = True
        assert backlog.feed() == 1
        item.refresh_from_db()
        assert item.status == Status.DONE
        assert item.attempts == 2

    def test_done_rows_are_pruned(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        consumer.synchronous = True
        sync(drive)
        PendingItem.objects.update(
            finished_at=timezone.now() - backlog.KEEP_DONE - datetime.timedelta(1),
        )
        backlog.feed()
        assert PendingItem.objects.count() == 0


class TestKinds:
    def _pending(self, drive, kind, document_id) -> PendingItem:
        external_id = (
            BacklogDummyAdapter.backends[drive.external_id]
            ._by_path(
                "/a.pdf",
            )
            .external_id
        )
        return backlog.enqueue(
            drive,
            spec(drive, "/a.pdf", etag="1", external_id=external_id),
            kind=kind,
            document_id=document_id,
        )

    def test_modified_becomes_new_version(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        document = DocumentFactory()
        handler = IndexingHandler(drive)
        handler.consume_pending(self._pending(drive, "modified", document.pk))
        (input_doc, _) = consumer.calls[0]
        assert input_doc.root_document_id == document.pk

    def test_split_copies_metadata(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        document = DocumentFactory(title="Old title")
        handler = IndexingHandler(drive)
        handler.consume_pending(self._pending(drive, "split", document.pk))
        (input_doc, overrides) = consumer.calls[0]
        assert input_doc.root_document_id is None
        assert overrides.title == "Old title"

    @pytest.mark.parametrize("kind", ["modified", "split"])
    def test_vanished_document_falls_back_to_new(
        self,
        consumer: Consumer,
        kind: str,
    ) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        handler = IndexingHandler(drive)
        handler.consume_pending(self._pending(drive, kind, 999_999))
        (input_doc, overrides) = consumer.calls[0]
        assert input_doc.root_document_id is None
        assert overrides.title is None

    def test_spec_round_trip(self) -> None:
        drive, _ = make_drive()
        original = spec(
            drive,
            "/a.pdf",
            size=3,
            modified=datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
            location_id=7,
        )
        data = backlog.spec_to_json(original)
        assert data["modified"] == "2026-01-02T03:04:05+00:00"
        restored = backlog.spec_from_json(data, token="t")
        assert restored.modified == original.modified
        assert restored.location_id == 7
        assert restored.pending == "t"


class TestTaskSignal:
    def _consume_task(self):
        task = mock.Mock()
        task.name = "documents.tasks.consume_file"
        return task

    def _input(self, token: str):
        return mock.Mock(source_location={"pending": token})

    def test_unfinished_consumption_counts_as_failed(
        self,
        consumer: Consumer,
    ) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        sync(drive)
        item = PendingItem.objects.get()
        with mock.patch.object(tasks.feed_backlog, "delay") as feed:
            signals.backlog_consumption_finished(
                task=self._consume_task(),
                args=[self._input(item.token)],
                retval=RuntimeError("OCR failed"),
                state="FAILURE",
            )
        item.refresh_from_db()
        assert item.status == Status.PENDING
        assert item.last_error == "OCR failed"
        feed.assert_called_once_with()

    def test_completed_consumption_stays_done(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        backend.create("/a.pdf", b"a")
        sync(drive)
        item = PendingItem.objects.get()
        backlog.complete(item.token)
        with mock.patch.object(tasks.feed_backlog, "delay") as feed:
            signals.backlog_consumption_finished(
                task=self._consume_task(),
                args=[self._input(item.token)],
                retval="Success",
                state="SUCCESS",
            )
        item.refresh_from_db()
        assert item.status == Status.DONE
        feed.assert_not_called()

    def test_other_tasks_are_ignored(self) -> None:
        task = mock.Mock()
        task.name = "documents.tasks.train_classifier"
        with mock.patch.object(backlog, "finished") as finished:
            signals.backlog_consumption_finished(task=task, args=[], state="SUCCESS")
        finished.assert_not_called()

    def test_regular_consumptions_are_ignored(self) -> None:
        with mock.patch.object(backlog, "finished") as finished:
            signals.backlog_consumption_finished(
                task=self._consume_task(),
                args=[mock.Mock(source_location=None)],
                state="SUCCESS",
            )
        finished.assert_not_called()

    def test_feed_task_respects_switch(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = False
        with mock.patch.object(backlog, "feed") as feed:
            assert tasks.feed_backlog() == 0
        feed.assert_not_called()


class TestProgress:
    def test_counts_and_estimate(self, consumer: Consumer) -> None:
        drive, backend = make_drive()
        for i in range(10):
            backend.create(f"/f{i}.pdf", b"%d" % i)
        sync(drive)
        for item in rows(status=Status.PROCESSING):
            backlog.complete(item.token)
        PendingItem.objects.filter(path="/f2.pdf").update(status=Status.FAILED)
        progress = backlog.progress(drive)
        assert progress.pending == 7
        assert progress.processing == 0
        assert progress.failed == 1
        assert progress.done_last_hour == 2
        # 7 left at 2 per hour
        assert progress.eta_seconds == 7 * 1800

    def test_no_estimate_without_rate(self) -> None:
        drive, _ = make_drive()
        backlog.enqueue(drive, spec(drive, "/a.pdf"))
        assert backlog.progress(drive).eta_seconds is None

    def test_drive_api_reports_backlog_and_retries(
        self,
        consumer: Consumer,
        admin_client,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive, backend = make_drive()
        backend.create("/bad.pdf", b"bad")
        consumer.synchronous = True
        consumer.fail_with = "broken"
        sync(drive)
        response = admin_client.get(f"/api/sources/drives/{drive.pk}/")
        assert response.status_code == 200
        assert response.json()["backlog"] == {
            "pending": 0,
            "processing": 0,
            "failed": 1,
            "done_last_hour": 0,
            "eta_seconds": None,
        }
        status = admin_client.get("/api/sources/status/").json()
        (entry,) = [d for d in status["drives"] if d["id"] == drive.pk]
        assert entry["backlog"]["failed"] == 1
        with (
            mock.patch.object(tasks.feed_backlog, "delay") as feed,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = admin_client.post(
                f"/api/sources/drives/{drive.pk}/retry-failed/",
            )
        assert response.status_code == 200
        assert response.json() == {"queued": 1}
        assert PendingItem.objects.get().status == Status.PENDING
        assert feed.called


class TestLoad:
    def test_ten_thousand_files(self, consumer: Consumer) -> None:
        """10,000 mocked files: queued in one run without downloads, then fed
        to completion with memory that does not grow with the backlog."""
        drive, backend = make_drive(page_size=1000)
        for i in range(10_000):
            backend.create(f"/Archive/{i // 500}/doc{i}.pdf", b"%d" % i)

        result = sync(drive)
        assert result.counts["queued"] == 10_000
        assert len(consumer.calls) == 2
        assert len(BacklogDummyAdapter.fetched) == 2
        for item in rows(status=Status.PROCESSING):
            backlog.complete(item.token)

        consumer.synchronous = True
        seen: list[str] = []

        def drain(n: int) -> int:
            fed = backlog.feed(limit=n)
            seen.extend(consumer.paths)
            consumer.calls.clear()  # the test double must not hold the memory
            return fed

        assert drain(4_000) == 4_000
        # pathlib interns the parts of every (unique) temporary path; that
        # table belongs to the interpreter, not to this code.
        ignore = [tracemalloc.Filter(inclusive=False, filename_pattern="*/pathlib/*")]
        gc.collect()
        tracemalloc.start()
        try:
            assert drain(500) == 500
            gc.collect()
            first = tracemalloc.take_snapshot().filter_traces(ignore)
            assert drain(2_000) == 2_000
            gc.collect()
            second = tracemalloc.take_snapshot().filter_traces(ignore)
        finally:
            tracemalloc.stop()
        growth = sum(stat.size_diff for stat in second.compare_to(first, "filename"))
        # Feeding 2,000 more files leaves no more than a few hundred KB behind.
        assert growth < 512 * 1024, growth
        assert drain(10_000) == 10_000 - 6_500 - 2
        assert backlog.feed() == 0
        assert PendingItem.objects.exclude(status=Status.DONE).count() == 0
        assert len(set(seen)) == len(seen) == 10_000
        assert backlog.progress(drive).pending == 0
