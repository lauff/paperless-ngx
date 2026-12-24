"""Deleting files with their documents, and bringing them back (#194)."""

from __future__ import annotations

import datetime
import os
from typing import TYPE_CHECKING

import pytest
from django.utils import timezone

from documents.models import Document
from documents.models import Tag
from documents.models import WorkflowAction
from documents.workflows.actions import execute_move_to_trash_action
from sources import deletion
from sources import fileops
from sources import removal
from sources import tasks
from sources.adapters import RemovedFile
from sources.consumer import LocationSpec
from sources.exceptions import SourceUnavailable
from sources.locations import store_location
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.on_purpose import deletes_files
from sources.on_purpose import keeps_files
from sources.on_purpose import on_purpose
from sources.services import add_rule
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.cloud import Crash
from sources.testing.cloud import crash_at

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper
    from rest_framework.test import APIClient

Status = DeletedFile.Status
Place = DeletedFile.Place
Wanted = DeletedFile.Wanted
Mode = SourceDrive.Mode


@pytest.fixture
def cloud(cloud: Cloud) -> Cloud:
    cloud.set_mode(Mode.MOVE_RENAME_DELETE)
    return cloud


def in_trash(document: Document) -> bool:
    return Document.deleted_objects.filter(pk=document.pk).exists()


def bin_paths(cloud: Cloud) -> list[str]:
    return sorted(f.path for f in cloud.backend.recycle_bin.values())


class TestOnPurpose:
    def test_only_inside_marked_functions(self) -> None:
        @deletes_files
        def delete() -> bool:
            return on_purpose()

        assert not on_purpose()
        assert delete()
        assert not on_purpose()
        with keeps_files():
            assert not delete()
        assert delete()

    def test_reset_after_an_error(self) -> None:
        @deletes_files
        def delete() -> None:
            raise ValueError

        with pytest.raises(ValueError):
            delete()
        assert not on_purpose()


class TestDelete:
    def test_file_goes_to_the_recycle_bin(self, cloud: Cloud) -> None:
        document = cloud.indexed("/Bills/a.pdf")
        copy = cloud.indexed("/Other/a.pdf")
        cloud.sync()
        cloud.delete(document)
        assert cloud.deleted_file(document).status == Status.COLLECTED
        assert "/Bills/a.pdf" in cloud.paths
        cloud.work()
        row = cloud.deleted_file(document)
        assert (row.status, row.place) == (Status.DONE, Place.RECYCLE_BIN)
        # The copy in another folder is a document of its own.
        assert cloud.paths == ["/Other/a.pdf"]
        assert bin_paths(cloud) == ["/Bills/a.pdf"]
        assert cloud.location(document).status == DocumentLocation.Status.DELETED
        cloud.sync()
        assert in_trash(document)
        assert not in_trash(copy)
        assert not PendingItem.objects.exists()

    def test_api(self, cloud: Cloud, admin_client: APIClient) -> None:
        document = cloud.indexed("/a.pdf")
        with cloud.capture(execute=True):
            response = admin_client.delete(f"/api/documents/{document.pk}/")
        assert response.status_code == 204
        cloud.work()
        assert cloud.paths == []

    def test_workflow(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        with cloud.capture(execute=True):
            execute_move_to_trash_action(WorkflowAction(), document, None)
        cloud.work()
        assert cloud.paths == []

    def test_inbox_tag_does_not_matter(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        document.tags.add(Tag.objects.create(name="Inbox", is_inbox_tag=True))
        cloud.delete(document)
        cloud.work()
        assert cloud.paths == []

    @pytest.mark.parametrize(
        "mode",
        [Mode.READ_ONLY, Mode.UPLOAD_ONLY, Mode.MOVE_RENAME],
    )
    def test_other_modes_keep_the_file(self, cloud: Cloud, mode: str) -> None:
        cloud.set_mode(mode)
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        # Also if the mode is switched on while the document is in the trash.
        cloud.set_mode(Mode.MOVE_RENAME_DELETE)
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        cloud.empty_trash(document)
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        assert IgnoredItem.objects.get().path == "/a.pdf"

    def test_mode_changed_before_the_deletion(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.set_mode(Mode.MOVE_RENAME)
        cloud.work()
        row = cloud.deleted_file(document)
        assert row.status == Status.FAILED
        assert "mode" in row.error
        assert cloud.paths == ["/a.pdf"]

    def test_plain_soft_delete_keeps_the_file(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        with cloud.capture(execute=True):
            document.delete()
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        assert cloud.deleted_file(document) is None

    def test_path_rule_keeps_the_file(self, cloud: Cloud) -> None:
        document = cloud.indexed("/Private/a.pdf")
        cloud.sync()
        add_rule(cloud.drive, kind=PathRule.Kind.EXCLUDE, expression="Private/")
        from sources.sync import request_full_resync

        request_full_resync(cloud.drive)
        cloud.sync()
        assert in_trash(document)
        cloud.work()
        assert cloud.paths == ["/Private/a.pdf"]

    def test_removed_source_keeps_the_files(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        backend = cloud.backend
        removal.request_drive_removal(cloud.drive)
        with cloud.capture(execute=True):
            assert removal.run(SourceDrive, cloud.drive.pk) == removal.DONE
        assert not SourceDrive.objects.filter(pk=cloud.drive.pk).exists()
        assert in_trash(document)
        assert [f.path for f in backend.files.values()] == ["/a.pdf"]
        assert not DeletedFile.objects.exists()

    def test_discarded_document_keeps_the_file(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        with cloud.capture(execute=True):
            tasks.discard_document(document.pk)
        cloud.work()
        assert cloud.paths == ["/a.pdf"]

    def test_deleting_again_in_the_trash(self, cloud: Cloud) -> None:
        cloud.set_mode(Mode.MOVE_RENAME)
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.set_mode(Mode.MOVE_RENAME_DELETE)
        cloud.delete(document)
        cloud.work()
        assert cloud.paths == ["/a.pdf"]

    def test_document_stored_by_paperless(self, cloud: Cloud, paperless_dirs) -> None:
        document = cloud.stored(paperless_dirs.originals_dir / "a.pdf")
        cloud.delete(document)
        assert cloud.deleted_file(document) is None

    def test_disabled(self, cloud: Cloud, settings: SettingsWrapper) -> None:
        document = cloud.indexed("/a.pdf")
        settings.SOURCES_ENABLED = False
        cloud.delete(document)
        assert cloud.deleted_file(document) is None


class TestOnlyTheIndexedFile:
    def test_changed_file_stays(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.backend.modify("/a.pdf", b"changed")
        cloud.work()
        row = cloud.deleted_file(document)
        assert (row.status, row.place) == (Status.FAILED, Place.SOURCE)
        assert row.error == deletion.CHANGED
        assert cloud.paths == ["/a.pdf"]
        # It is ignored once the document is gone, like with the other modes.
        cloud.empty_trash(document)
        assert not DeletedFile.objects.exists()
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        assert IgnoredItem.objects.exists()

    def test_moved_by_hand(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.backend.move("/a.pdf", "/Later/b.pdf")
        cloud.sync()
        assert cloud.location(document).path == "/Later/b.pdf"
        assert in_trash(document)
        cloud.work()
        assert cloud.paths == []
        assert cloud.deleted_file(document).path == "/Later/b.pdf"

    def test_deleted_by_hand_first(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.backend.delete("/a.pdf")
        cloud.work()
        assert cloud.deleted_file(document).status == Status.QUEUED  # sync first
        cloud.sync()
        cloud.wake_up()
        cloud.work()
        row = cloud.deleted_file(document)
        assert (row.status, row.place) == (Status.DONE, Place.GONE)

    def test_locked_file_is_deleted_later(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.backend.locked.add(cloud.location(document).external_id)
        cloud.delete(document)
        cloud.work()
        row = cloud.deleted_file(document)
        assert (row.status, row.started) == (Status.QUEUED, False)
        assert row.not_before > timezone.now()
        cloud.backend.locked.clear()
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == []

    def test_waits_for_a_running_move(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        CloudAdapter.hook = crash_at("after-move")
        cloud.change(document, title="b")
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        cloud.delete(document)
        FileOperation.global_objects.update(
            not_before=timezone.now() + datetime.timedelta(hours=1),
        )
        cloud.work()
        assert cloud.paths == ["/b.pdf"]
        assert cloud.deleted_file(document).status == Status.QUEUED
        cloud.wake_up()
        cloud.work()
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == []
        assert cloud.deleted_file(document).path == "/b.pdf"


class TestOffline:
    def test_deleted_later(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.backend.available = False
        cloud.delete(document)
        with pytest.raises(SourceUnavailable):
            cloud.work()
        row = cloud.deleted_file(document)
        assert (row.status, row.source_down) == (Status.QUEUED, True)
        assert in_trash(document)
        cloud.backend.available = True
        cloud.sync()
        cloud.work()
        assert cloud.paths == []

    def test_restoring_before_cancels(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.backend.available = False
        cloud.delete(document)
        with pytest.raises(SourceUnavailable):
            cloud.work()
        cloud.restore(document)
        assert cloud.deleted_file(document) is None
        cloud.backend.available = True
        cloud.sync()
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        assert not in_trash(document)
        assert cloud.location(document).status == DocumentLocation.Status.PRESENT

    def test_emptying_the_trash_does_not_cancel(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.backend.available = False
        cloud.delete(document)
        with pytest.raises(SourceUnavailable):
            cloud.work()
        cloud.empty_trash(document)
        assert not Document.global_objects.exists()
        cloud.backend.available = True
        # Not indexed again until it is deleted
        cloud.sync()
        assert not PendingItem.objects.exists()
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == []
        assert not DeletedFile.objects.exists()
        # If the user restores it, it is a new document.
        assert not IgnoredItem.objects.exists()
        cloud.backend.put_back(next(iter(cloud.backend.recycle_bin)))
        cloud.sync()
        assert PendingItem.objects.get().path == "/a.pdf"


class TestCrash:
    @pytest.mark.parametrize("step", ["before-delete", "after-delete"])
    @pytest.mark.parametrize("then", ["nothing", "restore", "empty"])
    def test_delete(self, cloud: Cloud, step: str, then: str) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        CloudAdapter.hook = crash_at(step)
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        row = cloud.deleted_file(document)
        assert (row.status, row.started) == (Status.RUNNING, True)
        if then == "restore":
            cloud.restore(document)
        elif then == "empty":
            cloud.empty_trash(document)
        cloud.sync()
        for _ in range(3):
            cloud.work()
        if then == "restore":
            assert cloud.paths == ["/a.pdf"]
            assert not in_trash(document)
            location = cloud.location(document)
            assert location.status == DocumentLocation.Status.PRESENT
            assert not DeletedFile.objects.exists()
        else:
            assert cloud.paths == []
            assert bin_paths(cloud) == ["/a.pdf"]
            assert DeletedFile.objects.exists() == (then == "nothing")
        cloud.sync()
        assert not PendingItem.objects.exists()

    @pytest.mark.parametrize("step", ["before-restore", "after-restore"])
    @pytest.mark.parametrize("sync", [True, False])
    def test_restore(self, cloud: Cloud, step: str, *, sync: bool) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.work()
        cloud.restore(document)
        CloudAdapter.hook = crash_at(step)
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        if sync:
            cloud.sync()
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        assert not DeletedFile.objects.exists()
        assert cloud.location(document).status == DocumentLocation.Status.PRESENT
        cloud.sync()
        assert not PendingItem.objects.exists()
        assert not in_trash(document)


class TestRestore:
    def test_from_the_recycle_bin(self, cloud: Cloud) -> None:
        document = cloud.indexed("/Bills/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.work()
        cloud.sync()
        cloud.restore(document)
        assert cloud.deleted_file(document).wanted == Wanted.RESTORED
        cloud.work()
        assert cloud.paths == ["/Bills/a.pdf"]
        assert cloud.deleted_file(document) is None
        location = cloud.location(document)
        assert location.status == DocumentLocation.Status.PRESENT
        assert location.deleted_at is None
        cloud.sync()
        assert not in_trash(document)
        assert not PendingItem.objects.exists()
        # And everything works again.
        cloud.change(document, title="b")
        cloud.work()
        assert cloud.paths == ["/Bills/b.pdf"]
        cloud.delete(document)
        cloud.work()
        assert cloud.paths == []

    def test_name_is_taken(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.work()
        cloud.backend.create("/a.pdf", b"another")
        cloud.restore(document)
        cloud.work()
        assert cloud.paths == ["/a (PPL-1).pdf", "/a.pdf"]
        assert cloud.location(document).path == "/a (PPL-1).pdf"

    def test_only_by_hand(self, cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(CloudAdapter, "by_hand", True)
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.work()
        cloud.restore(document)
        cloud.work()
        assert not in_trash(document)
        state = deletion.state(document.pk)
        assert state["status"] == Status.FAILED
        assert state["place"] == Place.RECYCLE_BIN
        assert state["error"] == deletion.BY_HAND
        cloud.sync()
        assert not in_trash(document)
        # The user does so.
        cloud.backend.put_back(next(iter(cloud.backend.recycle_bin)))
        cloud.sync()
        assert deletion.state(document.pk) is None
        assert cloud.location(document).status == DocumentLocation.Status.PRESENT
        assert not PendingItem.objects.exists()

    def test_user_restores_the_file(self, cloud: Cloud) -> None:
        """The document leaves the trash with it."""
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.work()
        cloud.sync()
        cloud.backend.put_back(next(iter(cloud.backend.recycle_bin)))
        cloud.sync()
        assert not in_trash(document)
        assert cloud.deleted_file(document) is None
        cloud.work()
        assert cloud.paths == ["/a.pdf"]

    def test_no_longer_in_the_recycle_bin(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.work()
        cloud.backend.recycle_bin.clear()
        cloud.restore(document)
        cloud.work()
        state = deletion.state(document.pk)
        assert state["error"] == deletion.NO_FILE
        assert not state["can_retry"]
        assert not in_trash(document)
        # Deleting and restoring once more makes no difference.
        cloud.delete(document)
        cloud.work()
        cloud.restore(document)
        cloud.work()
        assert deletion.state(document.pk)["error"] == deletion.NO_FILE

    def test_deleted_again_before_it_is_back(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.work()
        cloud.restore(document)
        cloud.delete(document)
        cloud.work()
        row = cloud.deleted_file(document)
        assert (row.status, row.wanted) == (Status.DONE, Wanted.DELETED)
        assert cloud.paths == []

    def test_deleted_again_while_it_comes_back(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.work()
        cloud.restore(document)

        def interfere(step: str, item: object) -> None:
            if step == "after-restore":
                CloudAdapter.hook = None
                cloud.delete(document)

        CloudAdapter.hook = interfere
        cloud.work()
        cloud.work()
        assert cloud.paths == []
        assert in_trash(document)
        assert cloud.deleted_file(document).status == Status.DONE

    def test_mode_was_reduced(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.work()
        cloud.set_mode(Mode.READ_ONLY)
        cloud.restore(document)
        cloud.work()
        assert cloud.paths == []
        row = cloud.deleted_file(document)
        assert (row.status, row.place) == (Status.FAILED, Place.RECYCLE_BIN)
        cloud.set_mode(Mode.MOVE_RENAME)
        with cloud.capture(execute=True):
            assert deletion.retry(deletion.failed()) == 1
        cloud.work()
        assert cloud.paths == ["/a.pdf"]

    def test_same_file_elsewhere_is_a_new_document(self, cloud: Cloud) -> None:
        """Only the file itself brings its document back from the trash."""
        document = cloud.indexed("/a.pdf")
        cloud.sync()
        cloud.delete(document)
        cloud.work()
        cloud.sync()
        from sources import moves

        location = cloud.location(document)
        spec = LocationSpec(
            drive_id=cloud.drive.pk,
            path="/New/a.pdf",
            external_id="id-new",
            size=location.size,
            sha256=location.sha256,
        )
        assert moves.resolve(spec).take_over is None
        old_place = LocationSpec(
            drive_id=cloud.drive.pk,
            path="/a.pdf",
            external_id="id-new",
            size=location.size,
            sha256=location.sha256,
        )
        assert moves.resolve(old_place).take_over.document == document


class TestMerged:
    """Two documents became one, because their files were identical."""

    @pytest.fixture
    def pair(self, cloud: Cloud) -> tuple[Document, Document]:
        cloud.set_mode(Mode.MOVE_RENAME)
        keep = cloud.indexed("/B/a.pdf")
        other = cloud.indexed("/A/a.pdf")
        cloud.sync()
        cloud.change(other, storage_path=cloud.storage_path("B/{{ title }}"))
        cloud.work()
        assert cloud.paths == ["/B/a.pdf"]
        assert in_trash(other)
        return keep, other

    def test_restore(self, cloud: Cloud, pair: tuple[Document, Document]) -> None:
        keep, other = pair
        row = cloud.deleted_file(other)
        assert (row.place, row.merged_into) == (Place.RECYCLE_BIN, keep.pk)
        cloud.restore(other)
        cloud.work()
        cloud.sync()
        cloud.work()
        assert cloud.paths == ["/A/a.pdf", "/B/a.pdf"]
        assert not in_trash(other)
        assert cloud.location(other).path == "/A/a.pdf"
        assert not PendingItem.objects.exists()

    @pytest.mark.parametrize("crash", [None, "after-upload"])
    def test_copy_of_the_remaining_file(
        self,
        cloud: Cloud,
        pair: tuple[Document, Document],
        crash: str | None,
    ) -> None:
        _keep, other = pair
        cloud.backend.recycle_bin.clear()
        cloud.restore(other)
        if crash:
            CloudAdapter.hook = crash_at(crash)
            with pytest.raises(Crash):
                cloud.work()
            CloudAdapter.hook = None
        cloud.work()
        cloud.sync()
        assert cloud.paths == ["/A/a.pdf", "/B/a.pdf"]
        location = cloud.location(other)
        assert (location.path, location.status) == ("/A/a.pdf", "present")
        assert location.sha256

    def test_never_without_a_file(
        self,
        cloud: Cloud,
        pair: tuple[Document, Document],
    ) -> None:
        _keep, other = pair
        cloud.backend.recycle_bin.clear()
        cloud.backend.modify("/B/a.pdf", b"changed since")
        cloud.restore(other)
        cloud.work()
        assert in_trash(other)
        row = cloud.deleted_file(other)
        assert row.status == Status.FAILED
        assert "without its file" in row.error

    def test_emptying_the_trash_keeps_the_other_file(
        self,
        cloud: Cloud,
        pair: tuple[Document, Document],
    ) -> None:
        keep, other = pair
        cloud.empty_trash(other)
        cloud.work()
        assert cloud.paths == ["/B/a.pdf"]
        assert not IgnoredItem.objects.exists()
        assert not in_trash(keep)


class TestConfirm:
    @pytest.fixture
    def documents(self, cloud: Cloud, settings: SettingsWrapper) -> list[Document]:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 2
        return [cloud.indexed(f"/{n}.pdf", str(n).encode()) for n in range(3)]

    def test_many_at_once(self, cloud: Cloud, documents: list[Document]) -> None:
        cloud.delete(*documents)
        cloud.work()
        assert len(cloud.paths) == 3
        assert deletion.to_confirm().count() == 3
        with cloud.capture(execute=True):
            assert deletion.confirm(deletion.to_confirm()) == 3
        cloud.work()
        assert cloud.paths == []

    def test_few(self, cloud: Cloud, documents: list[Document]) -> None:
        cloud.delete(*documents[:2])
        cloud.work()
        assert cloud.paths == ["/2.pdf"]
        # Shortly after, it counts as the same change.
        cloud.delete(documents[2])
        cloud.work()
        assert cloud.paths == ["/2.pdf"]

    def test_reject(self, cloud: Cloud, documents: list[Document]) -> None:
        cloud.delete(*documents)
        cloud.work()
        assert deletion.reject(deletion.to_confirm()) == 3
        cloud.work()
        assert len(cloud.paths) == 3
        assert in_trash(documents[0])

    def test_restore_cancels(self, cloud: Cloud, documents: list[Document]) -> None:
        cloud.delete(*documents)
        cloud.work()
        cloud.restore(documents[0])
        assert deletion.to_confirm().count() == 2

    def test_collects_until_nothing_follows(
        self,
        cloud: Cloud,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        document = cloud.indexed("/a.pdf")
        monkeypatch.setattr(fileops, "SETTLE_SECONDS", 60)
        cloud.delete(document)
        cloud.work()
        assert cloud.deleted_file(document).status == Status.COLLECTED


class TestQueue:
    def test_restart(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        assert not deletion.has_work()
        cloud.delete(document)
        assert fileops.has_work()
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        assert not deletion.has_work()

    def test_unexpected_error_is_tried_again(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")

        def fail(step: str, item: object) -> None:
            raise RuntimeError("bug")

        cloud.delete(document)
        CloudAdapter.hook = fail
        cloud.work()
        CloudAdapter.hook = None
        row = cloud.deleted_file(document)
        assert row.status == Status.QUEUED
        assert "bug" in row.error
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == []

    def test_dismiss(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.delete(document)
        cloud.backend.modify("/a.pdf", b"changed")
        cloud.work()
        assert deletion.dismiss(deletion.failed()) == 1
        assert in_trash(document)
        assert cloud.deleted_file(document) is None

    def test_what_deleting_does(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        assert deletion.on_delete(document.pk) == "recycle_bin"
        assert deletion.on_delete(document.pk + 1) == "keep"
        cloud.set_mode(Mode.MOVE_RENAME)
        assert deletion.on_delete(document.pk) == "keep"


# --------------------------------------------------------------------------
# With a Paperless trash folder: a real folder on the server
# --------------------------------------------------------------------------


class Folder(Cloud):
    """A source of the local adapter with a trash folder."""

    def __init__(self, capture, root: Path, trash_folder: str) -> None:
        self.root = root
        account = SourceAccount.objects.create(adapter_type="local", name="Local")
        drive = SourceDrive.objects.create(
            account=account,
            external_id=str(root),
            name="Folder",
            short_name="folder",
            mode=Mode.MOVE_RENAME_DELETE,
            trash_folder=trash_folder,
        )
        super().__init__(capture, drive=drive)

    @property
    def paths(self) -> list[str]:
        return sorted(
            f"/{path.relative_to(self.root).as_posix()}"
            for path in self.root.rglob("*")
            if path.is_file()
        )

    def add(self, path: str, content: bytes = b"content") -> Document:
        file = self.root / path.lstrip("/")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        os.utime(file, (1_700_000_000, 1_700_000_000))
        self.sync()
        pending = PendingItem.objects.get()
        from paperless_testing.factories import DocumentFactory
        from sources.backlog import spec_from_json

        document = DocumentFactory(
            filename=None,
            title=file.stem,
            mime_type="application/pdf",
        )
        store_location(document, spec_from_json(pending.spec))
        PendingItem.objects.all().delete()
        fileops.record_baselines()
        return document


@pytest.fixture
def folder(cloud: Cloud, tmp_path: Path) -> Folder:
    root = tmp_path / "folder"
    root.mkdir()
    return Folder(cloud.capture, root, "/.paperless-trash")


class TestTrashFolder:
    def test_delete_restore_purge(self, folder: Folder) -> None:
        document = folder.add("/Bills/a.pdf")
        folder.delete(document)
        folder.work()
        assert folder.paths == ["/.paperless-trash/a.pdf"]
        assert folder.deleted_file(document).place == Place.TRASH_FOLDER
        folder.sync()  # not indexed there, and the document stays in the trash
        assert in_trash(document)
        assert not PendingItem.objects.exists()

        folder.restore(document)
        folder.work()
        assert folder.paths == ["/Bills/a.pdf"]
        folder.sync()
        assert not in_trash(document)
        assert folder.location(document).path == "/Bills/a.pdf"
        assert folder.deleted_file(document) is None

        folder.delete(document)
        folder.work()
        folder.empty_trash(document)
        assert folder.paths == ["/.paperless-trash/a.pdf"]
        folder.work()
        assert folder.paths == []
        assert not DeletedFile.objects.exists()
        assert not IgnoredItem.objects.exists()

    def test_same_names(self, folder: Folder) -> None:
        first = folder.add("/A/a.pdf")
        second = folder.add("/B/a.pdf")
        folder.delete(first, second)
        folder.work()
        assert folder.paths == [
            "/.paperless-trash/a (PPL-1).pdf",
            "/.paperless-trash/a.pdf",
        ]
        folder.empty_trash(first)
        folder.work()
        folder.restore(second)
        folder.work()
        assert folder.paths == ["/B/a.pdf"]

    def test_crash_after_moving_there(
        self,
        folder: Folder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        other = folder.add("/B/a.pdf")
        document = folder.add("/A/a.pdf")
        folder.delete(other)
        folder.work()
        folder.delete(document)

        def crash(*args: object) -> None:
            raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(deletion, "_deleted", crash)
            with pytest.raises(Crash):
                folder.work()
        folder.work()
        # Its own file, not the one with the same name, size and date.
        row = folder.deleted_file(document)
        assert row.removed["path"] == "/.paperless-trash/a (PPL-1).pdf"
        folder.restore(document)
        folder.work()
        assert folder.paths == ["/.paperless-trash/a.pdf", "/A/a.pdf"]

    def test_user_takes_the_file_out(self, folder: Folder) -> None:
        document = folder.add("/a.pdf")
        folder.delete(document)
        folder.work()
        folder.sync()
        (folder.root / ".paperless-trash/a.pdf").rename(folder.root / "back.pdf")
        folder.sync()
        assert not in_trash(document)
        assert folder.location(document).path == "/back.pdf"
        assert not DeletedFile.objects.exists()

    def test_other_folder_later(self, folder: Folder) -> None:
        document = folder.add("/a.pdf")
        folder.delete(document)
        folder.work()
        SourceDrive.objects.filter(pk=folder.drive.pk).update(trash_folder="/Bin")
        folder.drive.refresh_from_db()
        folder.sync()
        assert in_trash(document)  # still not indexed in the old folder
        assert not PendingItem.objects.exists()
        folder.restore(document)
        folder.work()
        assert folder.paths == ["/a.pdf"]

    def test_switched_off(self, folder: Folder) -> None:
        document = folder.add("/a.pdf")
        SourceDrive.objects.filter(pk=folder.drive.pk).update(trash_folder="")
        folder.drive.refresh_from_db()
        assert deletion.on_delete(document.pk) == "gone"
        folder.delete(document)
        folder.work()
        assert folder.paths == []
        folder.restore(document)
        state = deletion.state(document.pk)
        assert (state["place"], state["error"]) == ("gone", deletion.NO_FILE)
        assert not in_trash(document)

    def test_file_in_the_trash_folder_was_replaced(self, folder: Folder) -> None:
        document = folder.add("/a.pdf")
        folder.delete(document)
        folder.work()
        (folder.root / ".paperless-trash/a.pdf").write_bytes(b"something else")
        folder.empty_trash(document)
        folder.work()
        assert folder.paths == ["/.paperless-trash/a.pdf"]

    def test_merge_uses_it_too(self, folder: Folder) -> None:
        folder.set_mode(Mode.MOVE_RENAME)
        folder.add("/B/a.pdf")
        other = folder.add("/A/a.pdf")
        folder.change(other, storage_path=folder.storage_path("B/{{ title }}"))
        folder.work()
        assert folder.paths == ["/.paperless-trash/a.pdf", "/B/a.pdf"]

    def test_not_a_target(self, folder: Folder) -> None:
        document = folder.add("/a.pdf")
        folder.change(
            document,
            storage_path=folder.storage_path(".paperless-trash/{{ title }}"),
        )
        operation = folder.operation(document)
        assert operation.status == FileOperation.Status.FAILED
        folder.work()
        assert folder.paths == ["/a.pdf"]


def test_removed_file_survives_json() -> None:
    import dataclasses
    import json

    from sources.adapters import RemovedTo

    removed = RemovedFile(place=RemovedTo.TRASH_FOLDER, path="/t/a.pdf", size=3)
    data = json.loads(json.dumps(dataclasses.asdict(removed)))
    assert RemovedFile(**data) == removed
