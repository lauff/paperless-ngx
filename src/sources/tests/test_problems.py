"""Failed files by cause, with retry and ignore (#175)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest

from sources import backlog
from sources import problems
from sources import tasks
from sources.consumer import LocationSpec
from sources.indexer import IndexingHandler
from sources.models import IgnoredItem
from sources.models import PendingItem
from sources.problems import Cause
from sources.registry import registry
from sources.services import reinclude
from sources.sync import SyncRunner
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

    from sources.models import SourceDrive

pytestmark = pytest.mark.django_db

Status = PendingItem.Status
Kind = PendingItem.Kind

UNSUPPORTED = "a.xlsx: Unsupported mime type text/html"
DAMAGED = "a.pdf: Error occurred while consuming document a.pdf: InputFileError: broken"


class ProblemsDummyAdapter(DummyAdapter):
    type_key = "dummy-problems"
    backends: dict[str, DummyBackend] = {}

    @property
    def backend(self) -> DummyBackend:
        return self.backends[self.drive.external_id]


@pytest.fixture(autouse=True)
def _setup(settings: Settings, tmp_path: Path) -> Iterator[None]:
    settings.DATA_DIR = tmp_path / "data"
    settings.SCRATCH_DIR = tmp_path / "scratch"
    settings.SOURCES_TMP_DIR = None
    settings.SOURCES_ENABLED = True
    settings.SOURCES_MAX_ATTEMPTS = 1
    ProblemsDummyAdapter.backends = {}
    registry.register(ProblemsDummyAdapter)
    yield
    registry.unregister(ProblemsDummyAdapter.type_key)


@pytest.fixture
def drive() -> SourceDrive:
    drive = SourceDriveFactory(account__adapter_type=ProblemsDummyAdapter.type_key)
    ProblemsDummyAdapter.backends[drive.external_id] = DummyBackend()
    return drive


@pytest.fixture
def feed() -> Iterator[mock.MagicMock]:
    with mock.patch.object(tasks.feed_backlog, "delay") as delay:
        yield delay


def failed(
    drive: SourceDrive,
    path: str = "/a.pdf",
    error: str = UNSUPPORTED,
    *,
    kind: str = Kind.NEW,
    status: str = Status.FAILED,
    external_id: str | None = None,
) -> PendingItem:
    if external_id is None:
        external_id = f"id{path}"
    spec = LocationSpec(drive_id=drive.pk, path=path, external_id=external_id)
    item = backlog.enqueue(drive, spec, kind=kind)
    item.status = status
    item.attempts = 3
    item.last_error = error
    item.save()
    return item


def ignored_paths(drive: SourceDrive) -> list[str]:
    return sorted(drive.ignored_items.values_list("path", flat=True))


class TestCause:
    @pytest.mark.parametrize(
        ("error", "cause"),
        [
            (UNSUPPORTED, Cause.UNSUPPORTED_TYPE),
            (DAMAGED, Cause.DAMAGED),
            (
                (
                    "a.jpg: Error occurred while consuming document a.jpg: "
                    "UnidentifiedImageError: cannot identify image file '/tmp/x.jpg'"
                ),
                Cause.DAMAGED,
            ),
            (
                (
                    "a.pdf: Unexpected error while consuming document a.pdf: "
                    "/tmp/x.pdf: invalid password"
                ),
                Cause.PASSWORD,
            ),
            (
                (
                    "a.docx: Error occurred while consuming document a.docx: Could not "
                    "parse /tmp/a.docx with tika server at tika:9998: "
                    "[Errno 111] Connection refused"
                ),
                Cause.SERVICE_UNAVAILABLE,
            ),
            (
                (
                    "a.docx: Error occurred while consuming document a.docx: Could not "
                    "parse /tmp/a.docx with tika server at tika:9998: "
                    "Client error '422 Unprocessable Entity'"
                ),
                Cause.CONVERSION_FAILED,
            ),
            (
                (
                    "a.eml: Error occurred while consuming document a.eml: "
                    "Error while converting email to PDF: 400 Bad Request"
                ),
                Cause.CONVERSION_FAILED,
            ),
            (
                "No result from the consumer, assuming it was interrupted",
                Cause.INTERRUPTED,
            ),
            ("OSError: [Errno 28] No space left on device", Cause.SOURCE_ERROR),
            ("ConnectError: Connection refused", Cause.SOURCE_ERROR),
            (
                (
                    "a.pdf: Error occurred while consuming document a.pdf: "
                    "SubprocessOutputError: x. See logs for more information."
                ),
                Cause.PROCESSING_FAILED,
            ),
            (
                "a.pdf: Unexpected error while consuming document a.pdf: boom",
                Cause.PROCESSING_FAILED,
            ),
            ("Consumption finished without indexing the file", Cause.OTHER),
            ("Rechnung.pdf: something new", Cause.OTHER),
            ("", Cause.OTHER),
        ],
    )
    def test_from_error(self, drive: SourceDrive, error: str, cause: Cause) -> None:
        failed(drive, error=error)
        assert problems.failed_items(drive).get().cause == cause

    def test_summary(self, drive: SourceDrive) -> None:
        failed(drive, "/a.pdf")
        failed(drive, "/b.pdf", kind=Kind.MODIFIED)
        failed(drive, "/c.pdf", DAMAGED)
        failed(drive, "/waiting.pdf", status=Status.PENDING)
        failed(SourceDriveFactory(), "/elsewhere.pdf")
        assert problems.summary(drive) == [
            {"cause": "unsupported_type", "count": 2, "ignorable": 1},
            {"cause": "damaged", "count": 1, "ignorable": 1},
        ]

    def test_select_needs_exactly_one_criterion(self, drive: SourceDrive) -> None:
        with pytest.raises(ValueError, match="either"):
            problems.select(drive)
        with pytest.raises(ValueError, match="either"):
            problems.select(drive, ids=[1], cause="other")


class TestIgnore:
    def test_moves_to_the_ignore_list(self, drive: SourceDrive) -> None:
        failed(drive, "/a.pdf")
        failed(drive, "/b.pdf", DAMAGED)
        assert problems.ignore(problems.select(drive, cause="damaged")) == 1
        item = drive.ignored_items.get()
        assert (item.external_id, item.path) == ("id/b.pdf", "/b.pdf")
        assert item.reason == IgnoredItem.Reason.MANUAL
        assert backlog.progress(drive).failed == 1

    def test_keeps_new_versions_of_indexed_files(self, drive: SourceDrive) -> None:
        """Ignoring them would remove the indexed document."""
        failed(drive, "/new.pdf")
        failed(drive, "/version.pdf", kind=Kind.MODIFIED)
        failed(drive, "/copy.pdf", kind=Kind.SPLIT)
        assert problems.ignore(problems.failed_items(drive)) == 1
        assert ignored_paths(drive) == ["/new.pdf"]
        assert backlog.progress(drive).failed == 2

    def test_file_without_id_is_kept(self, drive: SourceDrive) -> None:
        failed(drive, external_id="")
        assert problems.ignore(problems.failed_items(drive)) == 0
        assert PendingItem.objects.count() == 1

    def test_already_ignored(self, drive: SourceDrive) -> None:
        item = failed(drive)
        IgnoredItem.objects.create(
            drive=drive,
            external_id=item.spec["external_id"],
            path=item.path,
        )
        assert problems.ignore(problems.failed_items(drive)) == 1
        assert drive.ignored_items.count() == 1
        assert not PendingItem.objects.exists()

    def test_many(self, drive: SourceDrive) -> None:
        count = problems.BATCH * 2 + 1
        PendingItem.objects.bulk_create(
            PendingItem(
                drive=drive,
                key=f"id{i}",
                path=f"/{i}.pdf",
                spec={"external_id": f"id{i}"},
                status=Status.FAILED,
                last_error=UNSUPPORTED,
            )
            for i in range(count)
        )
        assert problems.ignore(problems.failed_items(drive)) == count
        assert drive.ignored_items.count() == count
        assert not PendingItem.objects.exists()

    def test_queued_by_a_running_sync(self, drive: SourceDrive) -> None:
        """A sync that started before the file was ignored queues it again;
        it is neither downloaded nor consumed."""
        dispatch = mock.Mock()
        handler = IndexingHandler(drive, dispatch=dispatch)
        IgnoredItem.objects.create(drive=drive, external_id="id/a.pdf", path="/a.pdf")
        row = failed(drive, status=Status.PROCESSING)
        with mock.patch.object(handler, "borrow") as borrow:
            handler.consume_pending(row)
        borrow.assert_not_called()
        dispatch.assert_not_called()
        assert not PendingItem.objects.exists()

    def test_lifecycle(self, drive: SourceDrive) -> None:
        """Fails, is ignored, stays away, and comes back when re-included."""
        backend = ProblemsDummyAdapter.backends[drive.external_id]
        backend.create("/a.pdf", b"a")
        before = backend.snapshot()

        def consume(input_doc, overrides) -> None:
            input_doc.original_file.unlink(missing_ok=True)
            backlog.finished(input_doc.source_location["pending"], error=UNSUPPORTED)

        def sync() -> None:
            from sources.sync import request_full_resync

            request_full_resync(drive)
            assert SyncRunner(drive).run(raise_errors=True).status == "ok"

        with mock.patch("sources.indexer.dispatch_consume", consume):
            sync()
            assert backlog.progress(drive).failed == 1
            assert problems.ignore(problems.failed_items(drive)) == 1
            sync()
            assert not PendingItem.objects.exists()
            reinclude(drive.ignored_items.get())
            sync()
            assert backlog.progress(drive).failed == 1
        assert backend.snapshot() == before


class TestApi:
    @pytest.fixture
    def url(self, drive: SourceDrive) -> str:
        return f"/api/sources/drives/{drive.pk}/problems/"

    @pytest.mark.parametrize(
        ("method", "suffix"),
        [("get", ""), ("get", "summary/"), ("post", "retry/"), ("post", "ignore/")],
    )
    def test_admins_only(
        self,
        user_client: APIClient,
        url: str,
        method: str,
        suffix: str,
    ) -> None:
        assert getattr(user_client, method)(url + suffix).status_code == 403

    def test_list(self, admin_client: APIClient, drive: SourceDrive, url: str) -> None:
        failed(drive, "/b.pdf")
        failed(drive, "/a.pdf", kind=Kind.MODIFIED)
        failed(drive, "/c.pdf", DAMAGED)
        data = admin_client.get(url, {"page_size": 2}).json()
        assert data["count"] == 3
        assert data["next"]
        first = data["results"][0]
        assert first.pop("id")
        first.pop("finished_at")
        assert first == {
            "path": "/a.pdf",
            "cause": "unsupported_type",
            "last_error": UNSUPPORTED,
            "attempts": 3,
            "ignorable": False,
        }
        data = admin_client.get(url, {"cause": "damaged"}).json()
        assert [p["path"] for p in data["results"]] == ["/c.pdf"]
        assert data["results"][0]["ignorable"] is True

    def test_summary(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        url: str,
    ) -> None:
        assert admin_client.get(f"{url}summary/").json() == []
        failed(drive)
        assert admin_client.get(f"{url}summary/").json() == [
            {"cause": "unsupported_type", "count": 1, "ignorable": 1},
        ]

    def test_retry(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        url: str,
        feed: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        item = failed(drive, "/a.pdf")
        failed(drive, "/b.pdf")
        failed(drive, "/c.pdf", DAMAGED)
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.post(
                f"{url}retry/",
                {"ids": [item.pk]},
                format="json",
            )
        assert response.json() == {"queued": 1}
        feed.assert_called_once_with()
        item.refresh_from_db()
        assert (item.status, item.attempts) == (Status.PENDING, 0)
        response = admin_client.post(
            f"{url}retry/",
            {"cause": "unsupported_type"},
            format="json",
        )
        assert response.json() == {"queued": 1}
        assert backlog.progress(drive).failed == 1

    def test_ignore_needs_no_sync(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        url: str,
        django_capture_on_commit_callbacks,
    ) -> None:
        item = failed(drive)
        with (
            mock.patch.object(tasks.sync_drive, "apply_async") as sync,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = admin_client.post(
                f"{url}ignore/",
                {"ids": [item.pk]},
                format="json",
            )
        assert response.json() == {"ignored": 1}
        sync.assert_not_called()
        assert ignored_paths(drive) == ["/a.pdf"]

    def test_other_drives_are_not_affected(
        self,
        admin_client: APIClient,
        url: str,
    ) -> None:
        item = failed(SourceDriveFactory())
        body = {"ids": [item.pk]}
        response = admin_client.post(f"{url}ignore/", body, format="json")
        assert response.json() == {"ignored": 0}
        response = admin_client.post(f"{url}retry/", body, format="json")
        assert response.json() == {"queued": 0}

    @pytest.mark.parametrize(
        "body",
        [{}, {"ids": []}, {"cause": "nonsense"}, {"ids": [1], "cause": "other"}],
    )
    def test_invalid_selection(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        url: str,
        body: dict,
    ) -> None:
        failed(drive)
        for action in ("retry", "ignore"):
            response = admin_client.post(f"{url}{action}/", body, format="json")
            assert response.status_code == 400
        assert backlog.progress(drive).failed == 1
