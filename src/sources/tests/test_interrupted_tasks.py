"""Task list entries of interrupted tasks (#185)."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from celery import current_app
from django.utils import timezone

from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.models import PaperlessTask
from documents.signals.handlers import before_task_publish_handler
from paperless_testing.factories import PaperlessTaskFactory
from paperless_testing.factories import UserFactory
from sources import backlog
from sources import interrupted_tasks
from sources import signals
from sources.consumer import LocationSpec
from sources.indexer import dispatch_consume
from sources.models import PendingItem
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django import DjangoCaptureOnCommitCallbacks
    from pytest_django.fixtures import Settings

pytestmark = pytest.mark.django_db

Status = PaperlessTask.Status
WORKER = "celery@new"


@pytest.fixture(autouse=True)
def active(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> mock.Mock:
    """What the running workers report. No other worker runs by default."""
    settings.SOURCES_ENABLED = True
    active = mock.Mock(return_value=None)
    monkeypatch.setattr(
        current_app.control,
        "inspect",
        mock.Mock(return_value=mock.Mock(active=active)),
    )
    monkeypatch.setattr(current_app.control, "ping", mock.Mock(return_value=[]))
    monkeypatch.setattr(signals, "_close_main_process_connection", mock.Mock())
    return active


def start_worker() -> None:
    with mock.patch("sources.tasks.feed_backlog.delay"):
        signals.release_interrupted_consumptions(sender=mock.Mock(hostname=WORKER))


def claimed_item(path: str = "/a.pdf") -> PendingItem:
    """A backlog file whose consumption was dispatched, with its entry."""
    drive = SourceDriveFactory()
    backlog.enqueue(drive, LocationSpec(drive_id=drive.pk, path=path))
    item = backlog.claim_next()
    assert item is not None
    PaperlessTaskFactory(task_id=item.token)
    return item


class TestWorkerStart:
    @pytest.mark.parametrize(
        "task_type",
        [PaperlessTask.TaskType.CONSUME_FILE, PaperlessTask.TaskType.MAIL_FETCH],
    )
    def test_abandoned_entries_are_closed(self, task_type: str) -> None:
        task = PaperlessTaskFactory(status=Status.STARTED, task_type=task_type)
        start_worker()
        task.refresh_from_db()
        assert task.status == Status.REVOKED
        assert task.date_done is not None
        assert "restart" in task.result_data["reason"]
        assert not task.acknowledged

    def test_tasks_of_live_workers_are_left_alone(self, active: mock.Mock) -> None:
        running = PaperlessTaskFactory(status=Status.STARTED)
        gone = PaperlessTaskFactory(status=Status.STARTED)
        active.return_value = {
            "celery@idle": [],
            "celery@busy": [{"id": running.task_id}],
        }
        start_worker()
        running.refresh_from_db()
        gone.refresh_from_db()
        assert running.status == Status.STARTED
        assert gone.status == Status.REVOKED

    def test_nothing_changes_if_workers_cannot_be_asked(
        self,
        active: mock.Mock,
    ) -> None:
        task = PaperlessTaskFactory(status=Status.STARTED)
        active.side_effect = OSError("no broker")
        start_worker()  # must not raise
        task.refresh_from_db()
        assert task.status == Status.STARTED

    def test_task_that_ends_meanwhile_keeps_its_result(
        self,
        active: mock.Mock,
    ) -> None:
        task = PaperlessTaskFactory(status=Status.STARTED)

        def finish() -> dict:
            PaperlessTask.objects.update(status=Status.SUCCESS)
            return {"celery@busy": []}

        active.side_effect = finish
        assert interrupted_tasks.close_started() == 0
        task.refresh_from_db()
        assert task.status == Status.SUCCESS

    def test_queued_and_finished_entries_are_left_alone(
        self,
        active: mock.Mock,
    ) -> None:
        kept = [Status.PENDING, Status.SUCCESS, Status.FAILURE, Status.REVOKED]
        for status in kept:
            PaperlessTaskFactory(status=status)
        start_worker()
        assert set(PaperlessTask.objects.values_list("status", flat=True)) == set(kept)
        active.assert_not_called()  # no delay without "started" entries

    def test_runs_even_if_the_backlog_fails(self) -> None:
        task = PaperlessTaskFactory(status=Status.STARTED)
        with mock.patch.object(backlog, "release_interrupted", side_effect=OSError):
            start_worker()
        task.refresh_from_db()
        assert task.status == Status.REVOKED

    def test_respects_switch(self, settings: Settings) -> None:
        settings.SOURCES_ENABLED = False
        task = PaperlessTaskFactory(status=Status.STARTED)
        start_worker()
        task.refresh_from_db()
        assert task.status == Status.STARTED


class TestBacklogFiles:
    @pytest.mark.parametrize("status", [Status.PENDING, Status.STARTED])
    def test_requeued_file_closes_its_entry(self, status: str) -> None:
        item = claimed_item()
        PaperlessTask.objects.update(status=status)
        if status == Status.STARTED:
            assert backlog.start(item.token, WORKER)
        start_worker()
        item.refresh_from_db()
        assert item.status == PendingItem.Status.PENDING
        task = PaperlessTask.objects.get()
        assert task.status == Status.REVOKED
        assert task.acknowledged
        assert "backlog" in task.result_data["reason"]

    def test_file_of_a_live_worker_keeps_its_entry(self, active: mock.Mock) -> None:
        item = claimed_item()
        PaperlessTask.objects.update(status=Status.STARTED)
        backlog.start(item.token, "celery@busy")
        current_app.control.ping.return_value = [{"celery@busy": {"ok": "pong"}}]
        active.return_value = {"celery@busy": [{"id": item.token}]}
        start_worker()
        assert PaperlessTask.objects.get().status == Status.STARTED

    def test_stale_consumption_closes_its_entry(self) -> None:
        claimed_item()
        PendingItem.objects.update(
            claimed_at=timezone.now() - backlog.STALE_AFTER * 2,
        )
        assert backlog.reclaim_stale() == 1
        assert PaperlessTask.objects.get().status == Status.REVOKED


class TestDispatch:
    def test_entry_names_the_file(
        self,
        tmp_path: Path,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """What is published gives upstream's handler all it needs."""
        owner = UserFactory()
        copy = tmp_path / "0a1b2c.pdf"
        copy.write_bytes(b"%PDF-1.4")
        input_doc = ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=copy,
            original_path=PurePosixPath("/docs/invoice.pdf"),
            source_location={"drive_id": 1, "path": "/invoice.pdf", "pending": "t0k"},
        )
        overrides = DocumentMetadataOverrides(owner_id=owner.pk)
        with (
            mock.patch("documents.tasks.consume_file.apply_async") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            dispatch_consume(input_doc, overrides)
        call = publish.call_args.kwargs
        before_task_publish_handler(
            headers={
                "task": "documents.tasks.consume_file",
                "id": call["task_id"],
                **call["headers"],
            },
            body=((), call["kwargs"], {}),
        )
        task = PaperlessTask.objects.get()
        assert task.task_id == "t0k"
        assert task.input_data["filename"] == "invoice.pdf"
        assert task.owner == owner
        assert task.trigger_source == PaperlessTask.TriggerSource.FOLDER_CONSUME
