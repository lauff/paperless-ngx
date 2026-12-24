"""Renaming and moving files in their source (#191)."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.utils import timezone

from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from sources import backlog
from sources import fileops
from sources import tasks
from sources.exceptions import AuthExpired
from sources.exceptions import OperationRefused
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import SyncState
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.cloud import Crash
from sources.testing.cloud import crash_at

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

Status = FileOperation.Status
Cause = FileOperation.Cause


@pytest.fixture
def inbox(db: None) -> Tag:
    return Tag.objects.create(name="Inbox", is_inbox_tag=True)


def assert_unharmed(cloud: Cloud, document: Document, path: str) -> None:
    """One file, one document, and the sync has nothing to add to it."""
    before = cloud.backend.snapshot()
    result = cloud.sync()
    assert result.status == "ok"
    assert not PendingItem.objects.exists()
    assert Document.global_objects.count() == Document.objects.count() == 1
    location = DocumentLocation.objects.get()
    assert location.document_id == document.pk
    assert location.path == path
    assert location.status == DocumentLocation.Status.PRESENT
    assert cloud.paths == [path]
    assert cloud.backend.snapshot() == before


class TestWhatMovesAFile:
    def test_title_renames(self, cloud: Cloud) -> None:
        document = cloud.indexed("/Letters/scan 1.pdf")
        cloud.sync()
        cloud.change(document, title="Contract: 2026")
        operation = cloud.operation(document)
        assert operation.status == Status.COLLECTED
        assert operation.old_path == "/Letters/scan 1.pdf"
        assert cloud.paths == ["/Letters/scan 1.pdf"]
        cloud.work()
        operation.refresh_from_db()
        assert operation.status == Status.DONE, operation.error
        assert operation.path == "/Letters/Contract- 2026.pdf"
        assert_unharmed(cloud, document, "/Letters/Contract- 2026.pdf")

    def test_storage_path_moves(self, cloud: Cloud) -> None:
        document = cloud.indexed(
            "/Inbox/bill.PDF",
            correspondent=Correspondent.objects.create(name="ACME"),
            created=datetime.date(2026, 3, 4),
        )
        path = cloud.storage_path("{{ correspondent }}/{{ created_year }}/{{ title }}")
        cloud.change(document, storage_path=path)
        cloud.work()
        # The extension stays exactly as it is
        assert_unharmed(cloud, document, "/ACME/2026/bill.PDF")

    def test_current_location_moves_within_the_source(self, cloud: Cloud) -> None:
        """Also a storage path that was never edited since the update."""
        document = cloud.indexed("/a.pdf")
        plain = StoragePath.objects.create(name="Plain", path="Sorted/{{ title }}")
        cloud.change(document, storage_path=plain)
        cloud.work()
        assert cloud.paths == ["/Sorted/a.pdf"]

    @pytest.mark.parametrize("what", ["tag", "correspondent", "custom field", "path"])
    def test_everything_the_path_uses(self, cloud: Cloud, what: str) -> None:
        template = (
            "{{ correspondent }}/{{ tag_list }}/"
            "{{ custom_fields|get_cf_value('Case', 'x') }}/{{ title }}"
        )
        path = cloud.storage_path(template)
        acme = Correspondent.objects.create(name="ACME")
        document = cloud.indexed("/ACME/x/a.pdf", correspondent=acme, storage_path=path)
        assert cloud.operation(document).status == Status.IDLE
        with cloud.capture(execute=True):
            if what == "tag":
                document.tags.add(Tag.objects.create(name="tax"))
                expected = "/ACME/tax/x/a.pdf"
            elif what == "correspondent":
                acme.name = "Umbrella"
                acme.save()
                expected = "/Umbrella/x/a.pdf"
            elif what == "custom field":
                field = CustomField.objects.create(
                    name="Case",
                    data_type=CustomField.FieldDataType.STRING,
                )
                CustomFieldInstance.objects.create(
                    document=document,
                    field=field,
                    value_text="C1",
                )
                expected = "/ACME/C1/a.pdf"
            else:
                path.path = "New/{{ title }}"
                path.save()
                expected = "/New/a.pdf"
        if what in {"correspondent", "path"}:
            # Upstream announces these in its own bulk task
            from documents.tasks import bulk_update_documents

            with cloud.capture(execute=True):
                bulk_update_documents([document.pk])
        cloud.work()
        assert cloud.paths == [expected]

    def test_title_does_not_matter_with_a_path_that_ignores_it(
        self,
        cloud: Cloud,
    ) -> None:
        path = cloud.storage_path("Fixed/{{ doc_pk }}")
        document = cloud.indexed("/Fixed/x.pdf", storage_path=path)
        cloud.change(document, title="Something else")
        assert cloud.operation(document).status == Status.IDLE

    def test_removing_the_storage_path_moves_nothing(self, cloud: Cloud) -> None:
        document = cloud.indexed("/Old/a.pdf")
        cloud.change(document, storage_path=cloud.storage_path("New/{{ title }}"))
        cloud.work()
        cloud.change(document, storage_path=None)
        cloud.work()
        assert cloud.paths == ["/New/a.pdf"]

    def test_changing_back_before_it_runs(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        cloud.change(document, title="a")
        assert cloud.operation(document).status == Status.IDLE
        cloud.work()
        assert cloud.paths == ["/a.pdf"]

    def test_other_changes_and_the_update_move_nothing(self, cloud: Cloud) -> None:
        """Documents from before the update do not match their path."""
        path = cloud.storage_path("Else/{{ title }}")
        document = cloud.indexed(
            "/scan0001.pdf",
            title="Nice title",
            storage_path=path,
            baseline=False,
        )
        tag = Tag.objects.create(name="t")
        with cloud.capture(execute=True):
            fileops.process()
        with cloud.capture(execute=True):
            document.tags.add(tag)
        cloud.change(document, content="new text")
        cloud.sync()
        cloud.work()
        assert cloud.operation(document).status == Status.IDLE
        assert cloud.paths == ["/scan0001.pdf"]
        cloud.change(document, title="Nicer title")
        cloud.work()
        assert cloud.paths == ["/Else/Nicer title.pdf"]

    def test_moved_by_hand_stays_there(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, storage_path=cloud.storage_path("P/{{ title }}"))
        cloud.work()
        cloud.backend.move("/P/a.pdf", "/Own/other.pdf")
        cloud.sync()
        with cloud.capture(execute=True):
            document.tags.add(Tag.objects.create(name="t"))
        cloud.work()
        assert_unharmed(cloud, document, "/Own/other.pdf")

    def test_versions_do_not_move_on_their_own(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        version = cloud.indexed("/b.pdf", b"2", root_document=document)
        cloud.change(version, title="c")
        cloud.work()
        assert "/b.pdf" in cloud.paths


class TestMode:
    @pytest.mark.parametrize("mode", ["read_only", "upload_only"])
    def test_lower_modes_only_change_the_document(
        self,
        cloud: Cloud,
        mode: str,
    ) -> None:
        cloud.set_mode(mode)
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        operation = cloud.operation(document)
        assert operation.status == Status.REFUSED
        assert "does not allow moving" in operation.error
        state = fileops.state(operation)
        assert state["can_retry"]
        # Switching the mode moves nothing ...
        cloud.set_mode("move_rename")
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        cloud.change(document, content="x")
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        # ... until somebody asks for it
        assert fileops.retry(cloud.operation(document)) == Status.COLLECTED
        cloud.work()
        assert cloud.paths == ["/b.pdf"]

    def test_the_mode_counts_when_it_runs(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        fileops.dispatch()
        assert cloud.operation(document).status == Status.QUEUED
        cloud.set_mode("read_only")
        cloud.work()
        assert cloud.operation(document).status == Status.REFUSED
        assert cloud.paths == ["/a.pdf"]

    @pytest.mark.parametrize("location", ["paperless", "source"])
    def test_other_storage_locations_wait_for_the_next_step(
        self,
        cloud: Cloud,
        location: str,
    ) -> None:
        other = Cloud(cloud.capture, "Private")
        document = cloud.indexed("/a.pdf")
        cloud.change(document, storage_path=other.storage_path("X/a", location))
        operation = cloud.operation(document)
        assert operation.status == Status.REFUSED
        assert "between sources" in operation.error
        cloud.work()
        assert cloud.paths == ["/a.pdf"]


class TestInvalidTarget:
    def test_excluded_folder(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        rule = PathRule.objects.create(
            drive=cloud.drive,
            kind=PathRule.Kind.EXCLUDE,
            expression="/Private/**",
            original="/Private/**",
        )
        path = cloud.storage_path("Private/{{ title }}")
        cloud.change(document, storage_path=path)
        operation = cloud.operation(document)
        assert operation.status == Status.FAILED
        assert "excluded by the path rules" in operation.error
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        # Valid again: the periodic run notices
        rule.delete()
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        assert cloud.paths == ["/Private/a.pdf"]

    @pytest.mark.parametrize(
        ("mode", "status"),
        [("move_rename", Status.FAILED), ("read_only", Status.IDLE)],
    )
    def test_path_without_a_name(
        self,
        cloud: Cloud,
        mode: str,
        status: str,
    ) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.set_mode(mode)
        cloud.change(document, storage_path=cloud.storage_path("..", "current"))
        operation = cloud.operation(document)
        assert operation.status == status
        assert ("could not be rendered" in operation.error) == (status == Status.FAILED)
        assert cloud.paths == ["/a.pdf"]

    def test_removed_source(self, cloud: Cloud) -> None:
        other = Cloud(cloud.capture, "Private")
        path = other.storage_path("X/{{ title }}")
        document = cloud.indexed("/a.pdf")
        other.drive.delete()
        cloud.change(document, storage_path=path)
        operation = cloud.operation(document)
        assert operation.status == Status.FAILED
        assert "'Private'" in operation.error
        assert "was removed" in operation.error

    def test_empty_title(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="...")
        assert cloud.operation(document).status == Status.FAILED
        cloud.change(document, title="fine")
        cloud.work()
        assert cloud.paths == ["/fine.pdf"]


class TestInbox:
    def test_waits_for_the_inbox_tag(self, cloud: Cloud, inbox: Tag) -> None:
        document = cloud.indexed("/a.pdf")
        with cloud.capture(execute=True):
            document.tags.add(inbox)
        cloud.change(document, title="b")
        cloud.change(document, title="c")
        assert cloud.operation(document).status == Status.WAITING
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        cloud.remove_tag(document, inbox)
        cloud.work()
        assert cloud.paths == ["/c.pdf"]

    def test_inbox_tag_deleted(self, cloud: Cloud, inbox: Tag) -> None:
        document = cloud.indexed("/a.pdf")
        document.tags.add(inbox)
        cloud.change(document, title="b")
        inbox.delete()
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        assert cloud.paths == ["/b.pdf"]

    def test_inbox_tag_added_while_queued(self, cloud: Cloud, inbox: Tag) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        fileops.dispatch()
        Document.tags.through.objects.create(document=document, tag=inbox)
        cloud.work()
        assert cloud.operation(document).status == Status.WAITING
        assert cloud.paths == ["/a.pdf"]


class TestNameConflicts:
    def test_number_and_never_overwriting(self, cloud: Cloud) -> None:
        cloud.backend.create("/B.pdf", b"mine")
        cloud.backend.create("/b (PPL-1).pdf", b"mine too")
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        cloud.work()
        assert cloud.paths == ["/B.pdf", "/b (PPL-1).pdf", "/b (PPL-2).pdf"]
        assert cloud.backend._by_path("/b.pdf").content == b"mine"
        # It is where it belongs, also when evaluated again
        cloud.change(document, content="x")
        assert fileops.retry(cloud.operation(document)) == Status.DONE
        cloud.work()
        assert "/b (PPL-2).pdf" in cloud.paths

    def test_two_documents_with_the_same_target(self, cloud: Cloud) -> None:
        path = cloud.storage_path("All/same")
        for number in range(3):
            document = cloud.indexed(f"/{number}.pdf", str(number).encode() * 9)
            cloud.change(document, storage_path=path)
        cloud.work()
        assert cloud.paths == [
            "/All/same (PPL-1).pdf",
            "/All/same (PPL-2).pdf",
            "/All/same.pdf",
        ]

    def test_only_the_case_changes(self, cloud: Cloud) -> None:
        document = cloud.indexed("/letter.pdf")
        cloud.change(document, title="Letter")
        cloud.work()
        assert_unharmed(cloud, document, "/Letter.pdf")


class TestObstacles:
    @pytest.fixture
    def document(self, cloud: Cloud) -> Document:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.change(document, title="b")
        return document

    def test_open_file_is_tried_again(self, cloud: Cloud, document: Document) -> None:
        external_id = cloud.location(document).external_id
        cloud.backend.locked.add(external_id)
        cloud.work()
        operation = cloud.operation(document)
        assert operation.status == Status.QUEUED
        assert operation.attempts == 1
        assert operation.not_before > timezone.now()
        cloud.work()  # not yet
        assert cloud.operation(document).attempts == 1
        cloud.backend.locked.clear()
        cloud.wake_up()
        cloud.work()
        assert_unharmed(cloud, document, "/b.pdf")

    def test_file_was_changed(self, cloud: Cloud, document: Document) -> None:
        cloud.backend.modify("/a.pdf", b"edited!")
        cloud.work()
        operation = cloud.operation(document)
        assert operation.status == Status.QUEUED
        assert "changed" in operation.error
        assert cloud.backend._by_path("/a.pdf").content == b"edited!"

    def test_file_was_touched(self, cloud: Cloud, document: Document) -> None:
        """The same content with a new time is still the same file."""
        cloud.backend.modify("/a.pdf", b"content")
        cloud.work()
        assert cloud.paths == ["/b.pdf"]

    def test_changed_between_check_and_move(
        self,
        cloud: Cloud,
        document: Document,
    ) -> None:
        def edit(step: str, item) -> None:
            if step == "before-move":
                cloud.backend.modify("/a.pdf", b"edited!")

        CloudAdapter.hook = edit
        cloud.work()
        assert cloud.operation(document).status == Status.QUEUED
        assert cloud.paths == ["/a.pdf"]

    def test_moved_by_hand_meanwhile(self, cloud: Cloud, document: Document) -> None:
        """A renamed file stays in the folder where the user put it."""
        cloud.backend.move("/a.pdf", "/Own/x.pdf")
        cloud.work()
        assert_unharmed(cloud, document, "/Own/b.pdf")

    def test_file_is_gone(self, cloud: Cloud, document: Document) -> None:
        cloud.backend.delete("/a.pdf")
        cloud.work()
        assert cloud.operation(document).status == Status.QUEUED
        cloud.sync()
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == []
        assert Document.deleted_objects.filter(pk=document.pk).exists()

    def test_refused_by_the_source(
        self,
        cloud: Cloud,
        document: Document,
        mocker,
    ) -> None:
        move = mocker.patch.object(
            CloudAdapter,
            "move",
            side_effect=OperationRefused("name not allowed"),
        )
        cloud.work()
        operation = cloud.operation(document)
        assert operation.status == Status.FAILED
        assert operation.error == "name not allowed"
        # Not again by itself, only on request or with another target
        with cloud.capture(execute=True):
            fileops.process()
        cloud.change(document, content="x")
        cloud.work()
        assert move.call_count == 1
        assert fileops.retry(cloud.operation(document)) == Status.COLLECTED
        cloud.work()
        assert move.call_count == 2
        mocker.stop(move)
        cloud.change(document, title="c")
        cloud.work()
        assert cloud.paths == ["/c.pdf"]

    def test_an_error_does_not_stop_the_others(
        self,
        cloud: Cloud,
        document: Document,
    ) -> None:
        other = cloud.indexed("/x.pdf", b"other")
        cloud.change(other, title="y")

        def hook(step: str, item) -> None:
            if step == "before-move" and item.path == "/a.pdf":
                raise RuntimeError("bug")

        CloudAdapter.hook = hook
        cloud.work()
        assert cloud.paths == ["/a.pdf", "/y.pdf"]
        operation = cloud.operation(document)
        assert operation.status == Status.QUEUED
        assert "bug" in operation.error

    def test_pause_grows(self, cloud: Cloud) -> None:
        pauses = [
            (fileops._later(n) - timezone.now()).total_seconds() for n in (1, 2, 3, 99)
        ]
        assert [round(p / 60) for p in pauses] == [1, 2, 4, 60]


class TestOffline:
    @pytest.mark.parametrize("error", [SourceUnavailable("down"), AuthExpired("x")])
    def test_waits_for_the_next_sync(self, cloud: Cloud, mocker, error) -> None:
        first, second = cloud.indexed("/1.pdf", b"1"), cloud.indexed("/2.pdf", b"22")
        cloud.change(first, title="one")
        cloud.change(second, title="two")
        stat = mocker.patch.object(CloudAdapter, "stat", side_effect=error)
        fileops.dispatch()
        with pytest.raises(type(error)):
            fileops.run_drive(cloud.drive.pk)
        assert stat.call_count == 1  # the second file is not even tried
        for document in (first, second):
            operation = cloud.operation(document)
            assert operation.status == Status.QUEUED
            assert operation.source_down
            assert operation.not_before is not None
        mocker.stop(stat)
        cloud.sync()
        cloud.work()
        assert cloud.paths == ["/one.pdf", "/two.pdf"]

    def test_connection_lost_after_the_move(self, cloud: Cloud) -> None:
        """The file was moved, but the answer never arrived."""
        document = cloud.indexed("/a.pdf")
        cloud.change(document, storage_path=cloud.storage_path("Q/{{ title }}"))

        def hook(step: str, item) -> None:
            if step == "after-move":
                CloudAdapter.hook = None
                raise SourceUnavailable("connection lost")

        CloudAdapter.hook = hook
        cloud.work(raise_errors=False)
        assert cloud.paths == ["/Q/a.pdf"]
        cloud.sync()  # sees the move as if done by hand
        cloud.work()
        assert_unharmed(cloud, document, "/Q/a.pdf")
        assert cloud.operation(document).status in {Status.DONE, Status.IDLE}

    def test_task_results(self, cloud: Cloud, mocker, settings) -> None:
        run = mocker.patch.object(fileops, "run_drive")
        task = tasks.run_file_operations
        run.side_effect = SourceUnavailable("down")
        assert task.run(1) == "error SourceUnavailable"
        run.side_effect = Throttled(5, "slow")
        retry = mocker.patch.object(task, "retry", side_effect=RuntimeError("retry"))
        with pytest.raises(RuntimeError):
            task.run(1)
        assert retry.call_args.kwargs["countdown"] == 5
        run.side_effect = None
        run.return_value = fileops.CONTINUE
        delay = mocker.patch.object(task, "delay")
        assert task.run(1) == fileops.CONTINUE
        delay.assert_called_once_with(1)
        settings.SOURCES_ENABLED = False
        assert task.run(1) == "disabled"
        assert tasks.dispatch_file_operations() == {}
        assert tasks.process_file_operations() == {}


class TestCrash:
    """The worker is killed at every step; afterwards the next one continues."""

    @pytest.mark.parametrize("synced", [False, True])
    @pytest.mark.parametrize("step", ["before-move", "after-move"])
    @pytest.mark.parametrize("target", ["rename", "move"])
    def test_move(
        self,
        cloud: Cloud,
        step: str,
        target: str,
        synced: bool,  # noqa: FBT001
    ) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        if target == "rename":
            cloud.change(document, title="b")
            expected = "/b.pdf"
        else:
            cloud.change(document, storage_path=cloud.storage_path("New/{{ title }}"))
            expected = "/New/a.pdf"
        CloudAdapter.hook = crash_at(step)
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        assert cloud.operation(document).status == Status.RUNNING
        if synced:
            cloud.sync()
            assert Document.objects.count() == 1
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        operation = cloud.operation(document)
        assert operation.status in {Status.DONE, Status.IDLE}, operation.error
        assert_unharmed(cloud, document, expected)

    def test_changed_again_after_the_crash(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        CloudAdapter.hook = crash_at("after-move")
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        cloud.change(document, title="c")
        cloud.work()  # finishes the first one and plans the next
        cloud.work()
        assert_unharmed(cloud, document, "/c.pdf")

    def test_file_changed_after_the_crash(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        CloudAdapter.hook = crash_at("after-move")
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        cloud.backend.modify("/b.pdf", b"edited!")
        cloud.work()
        assert cloud.paths == ["/b.pdf"]
        assert cloud.backend._by_path("/b.pdf").content == b"edited!"

    def test_trashed_after_the_crash(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        CloudAdapter.hook = crash_at("after-move")
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        document.delete()
        cloud.work()
        assert cloud.location(document).path == "/b.pdf"
        assert not Document.objects.exists()
        assert not DocumentLocation.objects.exists()
        Document.deleted_objects.get(pk=document.pk).restore(strict=False)
        assert_unharmed(cloud, document, "/b.pdf")

    def test_source_removed_after_the_crash(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        FileOperation.objects.update(status=Status.RUNNING, drive=None)
        with cloud.capture(execute=True):
            fileops.process()
        assert cloud.operation(document).status == Status.IDLE


class TestSyncInTheMiddle:
    @pytest.mark.parametrize("step", ["before-move", "after-move"])
    @pytest.mark.parametrize("full", [False, True])
    def test_no_second_document(
        self,
        cloud: Cloud,
        step: str,
        full: bool,  # noqa: FBT001
    ) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.change(document, storage_path=cloud.storage_path("New/{{ title }}"))

        def hook(current: str, item) -> None:
            if current == step:
                if full:
                    SyncState.objects.update(cursor=None)
                cloud.sync()

        CloudAdapter.hook = hook
        cloud.work()
        CloudAdapter.hook = None
        assert_unharmed(cloud, document, "/New/a.pdf")

    def test_listing_that_missed_the_file(self, cloud: Cloud) -> None:
        """Listed page by page, the file is in neither place."""
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        location = cloud.location(document)
        adapter = cloud.drive.get_adapter()
        assert not fileops.protects(location, adapter)
        cloud.change(document, title="b")
        cloud.work()
        location.refresh_from_db()
        assert fileops.protects(location, adapter)
        cloud.backend.delete("/b.pdf")  # really gone
        assert not fileops.protects(location, adapter)


class TestDispatch:
    def documents(self, cloud: Cloud, count: int, start: int = 0) -> list[Document]:
        return [
            cloud.indexed(f"/{n:03}.pdf", f"{n:03}".encode() * (n + 1))
            for n in range(start, start + count)
        ]

    def test_waits_until_the_change_is_complete(
        self,
        cloud: Cloud,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        requests = []
        monkeypatch.setattr(fileops, "SETTLE_SECONDS", 5)
        monkeypatch.setattr(fileops, "request_dispatch", lambda: requests.append(1))
        (document,) = self.documents(cloud, 1)
        cloud.change(document, title="b")
        assert requests == [1]
        assert fileops.dispatch() == {"queued": 0, "confirm": 0}
        assert requests == [1, 1]
        FileOperation.objects.update(
            collected_at=timezone.now() - datetime.timedelta(seconds=6),
        )
        assert fileops.dispatch() == {"queued": 1, "confirm": 0}

    def test_requests_are_bundled(self, monkeypatch, mocker) -> None:
        monkeypatch.undo()
        from django.core.cache import cache

        cache.delete("sources-fileops-dispatch")
        task = mocker.patch.object(tasks.dispatch_file_operations, "apply_async")
        for _ in range(3):
            fileops.request_dispatch()
        task.assert_called_once()
        cache.delete("sources-fileops-dispatch")

    def test_large_change_needs_a_confirmation(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 3
        documents = self.documents(cloud, 4)
        before = cloud.paths
        path = cloud.storage_path("New/{{ title }}")
        for document in documents:
            cloud.change(document, storage_path=path)
        cloud.work()
        assert cloud.paths == before
        assert fileops.to_confirm().count() == 4
        # Also after a restart and further changes
        with cloud.capture(execute=True):
            fileops.process()
        cloud.change(documents[0], title="renamed")
        cloud.work()
        assert cloud.paths == before
        assert fileops.confirm(fileops.to_confirm()) == 4
        cloud.work()
        assert cloud.paths == [
            "/New/001.pdf",
            "/New/002.pdf",
            "/New/003.pdf",
            "/New/renamed.pdf",
        ]
        # What was confirmed does not count for the next change
        cloud.change(documents[0], title="again")
        cloud.work()
        assert "/New/again.pdf" in cloud.paths

    def test_small_groups_add_up(self, cloud: Cloud, settings) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 3
        documents = self.documents(cloud, 6)
        for document in documents:
            cloud.change(document, title=f"new {document.title}")
            cloud.work()
        assert len([p for p in cloud.paths if p.startswith("/new")]) == 3
        assert fileops.to_confirm().count() == 3
        # Some time later it is a change of its own
        FileOperation.objects.update(
            queued_at=timezone.now() - datetime.timedelta(hours=1),
            collected_at=timezone.now() - datetime.timedelta(hours=1),
        )
        cloud.change(documents[0], title="later")
        cloud.work()
        assert "/later.pdf" in cloud.paths

    def test_zero_never_asks(self, cloud: Cloud, settings) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 0
        for document in self.documents(cloud, 5):
            cloud.change(document, title=f"new {document.title}")
        cloud.work()
        assert all(p.startswith("/new") for p in cloud.paths)

    def test_rejecting(self, cloud: Cloud, settings) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        first, second = self.documents(cloud, 2)
        for document in (first, second):
            cloud.change(document, title=f"new {document.title}")
        cloud.work()
        before = cloud.paths
        assert fileops.reject(fileops.to_confirm()) == 2
        with cloud.capture(execute=True):
            fileops.process()
        cloud.change(first, content="x")
        cloud.work()
        assert cloud.paths == before
        first.refresh_from_db()
        assert first.title == "new 000"  # kept in paperless
        cloud.change(first, title="newer")
        cloud.work()
        assert "/newer.pdf" in cloud.paths

    def test_paused_while_documents_are_split(self, cloud: Cloud, mocker) -> None:
        (document,) = self.documents(cloud, 1)
        cloud.change(document, title="b")
        split = mocker.patch("sources.splitting.in_the_way", return_value=True)
        assert fileops.dispatch() == {}
        assert fileops.run_drive(cloud.drive.pk) == fileops.PAUSED
        split.return_value = False
        cloud.work()
        assert cloud.paths == ["/b.pdf"]

    def test_only_one_worker_per_source(self, cloud: Cloud) -> None:
        (document,) = self.documents(cloud, 1)
        cloud.change(document, title="b")
        fileops.dispatch()
        with fileops._lock(f"fileops-{cloud.drive.pk}"):
            assert fileops.run_drive(cloud.drive.pk) == fileops.BUSY
        with fileops._lock("fileops-dispatch"):
            assert fileops.dispatch() == {}
        assert fileops.run_drive(cloud.drive.pk) == fileops.FINISHED

    def test_time_budget(self, cloud: Cloud) -> None:
        for document in self.documents(cloud, 2):
            cloud.change(document, title=f"new {document.title}")
        fileops.dispatch()
        assert fileops.run_drive(cloud.drive.pk, budget=0) == fileops.CONTINUE
        assert fileops.run_drive(cloud.drive.pk) == fileops.FINISHED

    def test_inactive_source_waits(self, cloud: Cloud) -> None:
        (document,) = self.documents(cloud, 1)
        cloud.change(document, title="b")
        fileops.dispatch()
        cloud.drive.active = False
        cloud.drive.save()
        cloud.work()
        assert cloud.paths == ["/000.pdf"]


@pytest.mark.usefixtures("fake_progress_manager")
class TestIndexing:
    """New files are consumed for real, with workflows and matching."""

    @pytest.fixture(autouse=True)
    def consume(self, cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
        from documents.tasks import consume_file

        monkeypatch.setattr(
            consume_file,
            "apply_async",
            lambda *, kwargs, headers, task_id: consume_file.apply(
                kwargs=kwargs,
                task_id=task_id,
                throw=True,
            ),
        )
        monkeypatch.setattr(tasks.feed_backlog, "delay", lambda *args: None)
        monkeypatch.setattr(tasks.process_file_operations, "delay", lambda: None)

    @pytest.fixture
    def matching(self, cloud: Cloud) -> StoragePath:
        path = cloud.storage_path("Sorted/{{ title }}")
        path.match = "test"
        path.matching_algorithm = StoragePath.MATCH_ANY
        path.is_insensitive = True
        path.save()
        return path

    def add_files(self, cloud: Cloud, content: bytes, names: list[str]) -> None:
        for name in names:
            # PDF readers ignore what follows the end of the file
            cloud.backend.create(f"/{name}.pdf", content + name.encode())

    def test_moved_when_the_backlog_is_done(
        self,
        cloud: Cloud,
        matching: StoragePath,
        paperless_dirs,
        simple_digital_pdf_file,
        mocker,
    ) -> None:
        self.add_files(cloud, simple_digital_pdf_file.read_bytes(), ["a", "b"])
        feed = mocker.patch.object(backlog, "feed")
        cloud.sync()
        mocker.stop(feed)
        first = PendingItem.objects.order_by("pk").first()
        PendingItem.objects.exclude(pk=first.pk).update(
            not_before=timezone.now() + datetime.timedelta(hours=1),
        )
        with cloud.capture(execute=True):
            backlog.feed()
        document = Document.objects.get()
        operation = cloud.operation(document)
        assert not operation.indexing
        assert (operation.status, operation.cause) == (
            Status.COLLECTED,
            Cause.INDEXING,
        )
        cloud.work()
        assert cloud.paths == ["/a.pdf", "/b.pdf"]  # one is still to come
        PendingItem.objects.update(not_before=None)
        with cloud.capture(execute=True):
            backlog.feed()
        cloud.work()
        assert cloud.paths == ["/Sorted/a.pdf", "/Sorted/b.pdf"]
        cloud.sync()
        assert Document.objects.count() == 2

    def test_limit_counts_over_groups_and_restarts(
        self,
        cloud: Cloud,
        matching: StoragePath,
        paperless_dirs,
        simple_digital_pdf_file,
        settings,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        content = simple_digital_pdf_file.read_bytes()
        self.add_files(cloud, content, ["a"])
        cloud.sync()
        with cloud.capture(execute=True):
            backlog.feed()
        cloud.work()
        assert cloud.paths == ["/Sorted/a.pdf"]  # within the limit
        for name in ("b", "c"):
            self.add_files(cloud, content, [name])
            cloud.sync()
            with cloud.capture(execute=True):
                backlog.feed()
            with cloud.capture(execute=True):
                fileops.process()
            cloud.work()
        assert cloud.paths == ["/Sorted/a.pdf", "/b.pdf", "/c.pdf"]
        assert fileops.confirm(fileops.to_confirm()) == 2
        cloud.work()
        assert cloud.paths == ["/Sorted/a.pdf", "/Sorted/b.pdf", "/Sorted/c.pdf"]

    def test_nothing_to_move(
        self,
        cloud: Cloud,
        paperless_dirs,
        simple_digital_pdf_file,
    ) -> None:
        """Names that paperless would write differently stay as they are."""
        name = "Bill 12:30. "
        self.add_files(cloud, simple_digital_pdf_file.read_bytes(), [name])
        cloud.sync()
        with cloud.capture(execute=True):
            backlog.feed()
        operation = FileOperation.objects.get()
        assert (operation.status, operation.indexing) == (Status.IDLE, False)
        assert fileops.state(operation) is None

    def test_missed_end_of_indexing(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf", baseline=False)
        fileops.file_indexed(document, "/a.pdf")
        cloud.change(document, title="b")
        assert cloud.operation(document).status == Status.IDLE
        with cloud.capture(execute=True):
            fileops.process()
        assert cloud.operation(document).indexing
        FileOperation.objects.update(
            created=timezone.now() - datetime.timedelta(hours=1),
        )
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        assert cloud.paths == ["/b.pdf"]


class TestWorkerStart:
    def test_continues_after_a_restart(self, cloud: Cloud, mocker) -> None:
        from sources.signals import release_interrupted_consumptions

        mocker.patch("sources.signals._close_main_process_connection")
        delay = mocker.patch.object(tasks.process_file_operations, "delay")
        release_interrupted_consumptions()
        delay.assert_not_called()
        document = cloud.indexed("/a.pdf", baseline=False)
        release_interrupted_consumptions()  # e.g. the first start after the update
        assert delay.call_count == 1
        fileops.record_baselines()
        release_interrupted_consumptions()
        assert delay.call_count == 1
        cloud.change(document, title="b")
        release_interrupted_consumptions()
        assert delay.call_count == 2
