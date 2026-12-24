"""Moving files between sources and into paperless' own storage (#193).

The most important property is checked everywhere: whatever happens, there is
exactly one file with the content afterwards, and the document has it.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.utils import timezone

from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import backlog
from sources import fileops
from sources import merging
from sources import transfers
from sources.access import open_original
from sources.exceptions import FileLocked
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.exceptions import SourceUnavailable
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.models import SyncState
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.cloud import Crash
from sources.testing.cloud import crash_at
from sources.testing.dummy import DummyAdapter

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

    from paperless_testing.dirs import PaperlessDirs

Status = FileOperation.Status
Kind = FileOperation.Kind

CONTENT = b"the only content"


@pytest.fixture
def cloud(cloud: Cloud, paperless_dirs: PaperlessDirs) -> Cloud:
    """Paperless' own storage is part of the game here."""
    return cloud


@pytest.fixture
def private(cloud: Cloud) -> Cloud:
    return Cloud(cloud.capture, "Private")


@pytest.fixture
def originals(cloud: Cloud, settings: SettingsWrapper) -> Callable[[], dict[str, Any]]:
    """Every file in paperless' own storage, also hidden ones."""
    root = Path(settings.ORIGINALS_DIR)

    def files() -> dict[str, bytes]:
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
        }

    return files


def settle(*clouds: Cloud) -> None:
    """Let everything run until nothing is left to do."""
    for _round in range(4):
        fileops.FileOperation.global_objects.update(not_before=None)
        with clouds[0].capture(execute=True):
            fileops.process()
        clouds[0].work(raise_errors=False)
        for cloud in clouds:
            cloud.sync()
            PendingItem.objects.update(not_before=None)
            with cloud.capture(execute=True):
                backlog.feed()


def assert_one_file(
    document: Document,
    contents: list[tuple[str, bytes]],
    path: str,
    drive: SourceDrive | None,
) -> None:
    assert contents == [(path, CONTENT)]
    document = Document.global_objects.get(pk=document.pk)
    assert Document.global_objects.count() == 1
    assert document.deleted_at is None
    if drive is None:
        assert document.filename == path
        assert not DocumentLocation.global_objects.exists()
    else:
        assert not document.filename
        location = DocumentLocation.global_objects.get()
        assert (location.drive_id, location.path) == (drive.pk, path)
        assert location.status == DocumentLocation.Status.PRESENT
        assert location.document_id == document.pk
    with open_original(document) as stream:
        assert stream.read() == CONTENT
    assert not PendingItem.objects.exclude(status=PendingItem.Status.DONE).exists()


class TestBetweenSources:
    @pytest.mark.parametrize("direct", [False, True])
    def test_moves_with_everything(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        direct: bool,  # noqa: FBT001
    ) -> None:
        CloudAdapter.direct = direct
        document = cloud.indexed("/In/a.pdf", CONTENT, title="Invoice")
        modified = cloud.location(document).modified
        cloud.sync()
        path = private.storage_path("Bills/{{ title }}")
        cloud.change(document, storage_path=path)
        operation = cloud.operation(document)
        assert (operation.kind, operation.status) == (Kind.TRANSFER, Status.COLLECTED)
        assert fileops.state(operation)["target"] == "/private/Bills/Invoice.pdf"
        assert operation.old_drive == cloud.drive
        cloud.work()
        operation = cloud.operation(document)
        assert (operation.status, operation.error) == (Status.DONE, "")
        assert operation.old_file is None
        assert operation.attempts == 1
        assert cloud.paths == []
        location = cloud.location(document)
        assert location.sha256
        if not direct:
            assert abs((location.modified - modified).total_seconds()) < 60
        settle(cloud, private)
        assert_one_file(
            document,
            contents(cloud, private, originals),
            "/Bills/Invoice.pdf",
            private.drive,
        )

    def test_there_and_back(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
    ) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        there = private.storage_path("X/{{ title }}")
        back = cloud.storage_path("{{ title }}")
        for path, target in ((there, private), (back, cloud), (there, private)):
            cloud.change(document, storage_path=path)
            cloud.work()
            settle(cloud, private)
            assert_one_file(
                document,
                contents(cloud, private, originals),
                "/X/a.pdf" if target is private else "/a.pdf",
                target.drive,
            )

    def test_path_and_location_changed_together_move_once(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        steps = record_steps()
        cloud.change(document, storage_path=cloud.storage_path("One/{{ title }}"))
        cloud.change(
            document,
            title="b",
            storage_path=private.storage_path("Two/{{ title }}"),
        )
        cloud.work()
        cloud.work()
        assert private.paths == ["/Two/b.pdf"]
        assert [step for step in steps if step.startswith("after")] == [
            "after-upload",
            "after-delete",
        ]

    def test_the_storage_location_is_changed(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        """All documents of the storage path follow."""
        path = cloud.storage_path("A/{{ title }}")
        documents = [cloud.indexed(f"/{i}.pdf", b"%d" % i) for i in range(3)]
        for document in documents:
            cloud.change(document, storage_path=path)
        cloud.work()
        assert cloud.paths == ["/A/0.pdf", "/A/1.pdf", "/A/2.pdf"]
        path.source_target.drive = private.drive
        path.source_target.save()
        with cloud.capture(execute=True):
            for document in documents:
                fileops.evaluate(document.pk)
        cloud.work()
        assert cloud.paths == []
        assert private.paths == ["/A/0.pdf", "/A/1.pdf", "/A/2.pdf"]

    def test_taken_name(self, cloud: Cloud, private: Cloud) -> None:
        private.backend.create("/X/a.pdf", b"other")
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("X/{{ title }}"))
        cloud.work()
        assert private.paths == ["/X/a (PPL-1).pdf", "/X/a.pdf"]
        assert private.backend._by_path("/X/a.pdf").content == b"other"
        cloud.change(document, correspondent=None)
        assert cloud.operation(document).status == Status.DONE

    def test_permissions_of_the_new_source(
        self,
        cloud: Cloud,
        private: Cloud,
        mocker: MockerFixture,
    ) -> None:
        share = mocker.patch.object(transfers, "share_with_source")
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("a"))
        cloud.work()
        share.assert_called_once_with(document, private.drive.pk)

    def test_versions_move_along(self, cloud: Cloud, private: Cloud) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        DocumentFactory(
            root_document=document,
            version_index=1,
            filename=None,
            checksum=document.checksum,
        )
        cloud.change(document, storage_path=private.storage_path("a"))
        cloud.work()
        assert private.paths == ["/a.pdf"]
        assert cloud.location(document).drive == private.drive

    @pytest.mark.parametrize(
        ("old_mode", "new_mode", "error"),
        [
            ("read_only", "move_rename", "'Business' does not allow moving"),
            ("upload_only", "move_rename", "'Business' does not allow moving"),
            ("move_rename", "read_only", "'Private' is read only"),
        ],
    )
    def test_modes(
        self,
        cloud: Cloud,
        private: Cloud,
        old_mode: str,
        new_mode: str,
        error: str,
    ) -> None:
        cloud.set_mode(old_mode)
        private.set_mode(new_mode)
        steps = record_steps()
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("X/a"))
        operation = cloud.operation(document)
        assert operation.status == Status.REFUSED
        assert error in operation.error
        cloud.work()
        assert (cloud.paths, private.paths) == (["/a.pdf"], [])
        assert steps == []  # nothing was copied out of it either

    def test_upload_only_is_enough_for_the_target(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        private.set_mode("upload_only")
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("X/a"))
        cloud.work()
        assert (cloud.paths, private.paths) == ([], ["/X/a.pdf"])

    def test_target_excluded_or_closed(self, cloud: Cloud, private: Cloud) -> None:
        PathRule.objects.create(
            drive=private.drive,
            kind=PathRule.Kind.EXCLUDE,
            expression="/X/**",
            original="/X/**",
        )
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("X/a"))
        assert "excluded by the path rules" in cloud.operation(document).error
        CloudAdapter.allow_upload = False
        cloud.change(document, storage_path=private.storage_path("Y/a"))
        operation = cloud.operation(document)
        assert operation.status == Status.FAILED
        assert "does not accept files" in operation.error

    def test_identical_file_in_the_target_folder(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        keep = private.indexed("/X/old name.pdf", CONTENT)
        document = cloud.indexed("/a.pdf", CONTENT)
        tag = Tag.objects.create(name="Tax")
        document.tags.add(tag)
        cloud.change(document, storage_path=private.storage_path("X/{{ title }}"))
        operation = cloud.operation(document)
        assert merging.expected_twins(fileops.plans([operation])) == {
            document.pk: "/X/old name.pdf",
        }
        cloud.work()
        assert (cloud.paths, private.paths) == ([], ["/X/old name.pdf"])
        assert list(Document.objects.all()) == [keep]
        assert list(keep.tags.all()) == [tag]
        assert cloud.operation(document).merged_into == keep.pk

    def test_identical_file_with_another_owner(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        private.indexed("/X/a.pdf", CONTENT, owner=UserFactory())
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("X/{{ title }}"))
        cloud.work()
        assert private.paths == ["/X/a (PPL-1).pdf", "/X/a.pdf"]
        assert Document.objects.count() == 2

    def test_both_sources_show_the_same_folder(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        """The identical file at the target is the file itself."""
        document = cloud.indexed("/Shared/a.pdf", CONTENT)
        private.indexed("/a.pdf", CONTENT)
        (own,) = cloud.backend.files.values()
        (same,) = private.backend.files.values()
        same.modified = own.modified
        cloud.change(document, storage_path=private.storage_path("{{ title }}"))
        cloud.work()
        operation = cloud.operation(document)
        assert operation.status == Status.FAILED
        assert "the same folder" in operation.error
        assert (cloud.paths, private.paths) == (["/Shared/a.pdf"], ["/a.pdf"])

    def test_id_of_a_file_that_is_gone(self, cloud: Cloud, private: Cloud) -> None:
        """Inodes are used again before the sync notices that the file is gone."""
        gone = private.indexed("/old.pdf", b"old")
        private.backend.files.clear()
        private.backend._ids = iter(["1", "2"])
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("{{ title }}"))
        cloud.work()
        location = cloud.location(document)
        assert (location.external_id, location.path) == ("id-1", "/a.pdf")
        assert list(Document.objects.all()) == [document]
        assert Document.deleted_objects.get() == gone

    def test_confirmation_counts_transfers(
        self,
        cloud: Cloud,
        private: Cloud,
        settings: SettingsWrapper,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        path = private.storage_path("{{ title }}")
        for name in ("a", "b"):
            document = cloud.indexed(f"/{name}.pdf", name.encode())
            cloud.change(document, storage_path=path)
        cloud.work()
        assert private.paths == []
        with cloud.capture(execute=True):
            assert fileops.confirm(fileops.to_confirm()) == 2
        cloud.work()
        assert private.paths == ["/a.pdf", "/b.pdf"]

    def test_waits_while_its_source_is_indexed(
        self,
        cloud: Cloud,
        private: Cloud,
    ) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        PendingItem.objects.create(drive=cloud.drive, key="b", path="/b.pdf")
        cloud.change(document, storage_path=private.storage_path("{{ title }}"))
        FileOperation.objects.update(cause=FileOperation.Cause.INDEXING)
        cloud.work()
        assert private.paths == []
        PendingItem.objects.all().delete()
        cloud.work()
        assert private.paths == ["/a.pdf"]


def contents(
    cloud: Cloud,
    private: Cloud,
    originals: Callable,
) -> list[tuple[str, bytes]]:
    """Every file that exists anywhere."""
    return [
        *((f.path, f.content) for f in cloud.backend.files.values()),
        *((f.path, f.content) for f in private.backend.files.values()),
        *originals().items(),
    ]


def record_steps() -> list[str]:
    steps: list[str] = []
    CloudAdapter.hook = lambda step, item: steps.append(step)
    return steps


class TestIntoPaperless:
    def test_becomes_a_normal_document(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
    ) -> None:
        document = cloud.indexed("/In/a.pdf", CONTENT, title="Invoice")
        cloud.sync()
        path = cloud.storage_path("Bills/{{ title }}", "paperless")
        cloud.change(document, storage_path=path)
        operation = cloud.operation(document)
        assert (operation.kind, operation.status) == (Kind.STORE, Status.COLLECTED)
        assert fileops.state(operation)["target"] == "/Bills/Invoice.pdf"
        cloud.work()
        operation = cloud.operation(document)
        assert (operation.status, operation.error) == (Status.DONE, "")
        assert fileops.state(operation)["target"] == "/Bills/Invoice.pdf"
        settle(cloud, private)
        assert_one_file(
            document,
            contents(cloud, private, originals),
            "Bills/Invoice.pdf",
            None,
        )
        # From now on upstream's rules apply
        cloud.change(document, title="Renamed")
        assert originals() == {"Bills/Renamed.pdf": CONTENT}

    def test_and_back_into_a_source(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
    ) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        stored = cloud.storage_path("P/{{ title }}", "paperless")
        source = private.storage_path("S/{{ title }}")
        for _round in range(2):
            cloud.change(document, storage_path=stored)
            cloud.work()
            assert originals() == {"P/a.pdf": CONTENT}
            cloud.change(document, storage_path=source)
            cloud.work()
            settle(cloud, private)
            assert_one_file(
                document,
                contents(cloud, private, originals),
                "/S/a.pdf",
                private.drive,
            )

    def test_the_archived_version_follows(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
    ) -> None:
        archive = Path(settings.ARCHIVE_DIR) / "0000001.pdf"
        archive.write_bytes(b"archive")
        document = cloud.indexed(
            "/a.pdf",
            CONTENT,
            archive_filename=archive.name,
            archive_checksum="x",
        )
        path = cloud.storage_path("Bills/{{ title }}", "paperless")
        cloud.change(document, storage_path=path)
        cloud.work()
        document.refresh_from_db()
        assert document.archive_filename == "Bills/a.pdf"
        assert document.archive_path.read_bytes() == b"archive"

    def test_taken_name(
        self,
        cloud: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
    ) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        other = Path(settings.ORIGINALS_DIR) / "Bills" / "a.pdf"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"other")
        path = cloud.storage_path("Bills/{{ title }}", "paperless")
        cloud.change(document, storage_path=path)
        cloud.work()
        assert originals() == {"Bills/a.pdf": b"other", "Bills/a_01.pdf": CONTENT}

    @pytest.mark.parametrize("mode", ["read_only", "upload_only"])
    def test_modes(self, cloud: Cloud, originals: Callable, mode: str) -> None:
        cloud.set_mode(mode)
        steps = record_steps()
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=cloud.storage_path("X/a", "paperless"))
        cloud.work()
        assert cloud.operation(document).status == Status.REFUSED
        assert cloud.paths == ["/a.pdf"]
        assert originals() == {}
        assert steps == []

    def test_documents_with_versions_stay(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        DocumentFactory(root_document=document, version_index=1, filename=None)
        cloud.change(document, storage_path=cloud.storage_path("a", "paperless"))
        operation = cloud.operation(document)
        assert operation.status == Status.REFUSED
        assert "several versions" in operation.error
        assert cloud.paths == ["/a.pdf"]

    def test_identical_file_in_the_folder(
        self,
        cloud: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
    ) -> None:
        folder = Path(settings.ORIGINALS_DIR)
        path = cloud.storage_path("X/{{ title }}", "paperless")
        elsewhere = cloud.stored(folder / "elsewhere.pdf", CONTENT)
        keep = cloud.stored(folder / "keep.pdf", CONTENT, title="k")
        cloud.change(keep, storage_path=path)
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=path)
        cloud.work()
        assert cloud.paths == []
        assert originals()["X/k.pdf"] == CONTENT
        assert set(Document.objects.all()) == {elsewhere, keep}
        assert cloud.operation(document).merged_into == keep.pk

    def test_missing_twin_is_not_used(
        self,
        cloud: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
    ) -> None:
        path = cloud.storage_path("X/{{ title }}", "paperless")
        keep = cloud.stored(Path(settings.ORIGINALS_DIR) / "k.pdf", CONTENT, title="k")
        cloud.change(keep, storage_path=path)
        keep.refresh_from_db()
        Path(keep.source_path).write_bytes(b"damaged")
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=path)
        cloud.work()
        assert originals() == {"X/a.pdf": CONTENT, "X/k.pdf": b"damaged"}
        assert Document.objects.count() == 2


class TestFromPaperless:
    """Uploading a new document is tested in test_uploads."""

    def test_old_document_without_an_operation(
        self,
        cloud: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
    ) -> None:
        document = cloud.stored(
            Path(settings.ORIGINALS_DIR) / "old.pdf",
            CONTENT,
            title="old",
        )
        FileOperation.objects.all().hard_delete()
        cloud.change(document, title="older")
        assert not FileOperation.objects.exists()
        cloud.change(document, storage_path=cloud.storage_path("X/{{ title }}"))
        cloud.work()
        assert cloud.paths == ["/X/older.pdf"]
        assert originals() == {}

    def test_assigned_before_the_update(
        self,
        cloud: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
    ) -> None:
        """It only moves once its target changes (see migration 0015)."""
        path = cloud.storage_path("X/{{ title }}")
        document = cloud.stored(
            Path(settings.ORIGINALS_DIR) / "old.pdf",
            CONTENT,
            title="old",
        )
        StoragePath.objects.filter(pk=path.pk).update(name="X")
        Document.objects.update(storage_path=path)
        FileOperation.objects.update(base_path=fileops.UNKNOWN, base_name="")
        assert fileops.has_work()
        assert fileops.record_baselines()
        assert not fileops.has_work()
        cloud.work()
        assert cloud.paths == []
        cloud.change(document, title="new")
        cloud.work()
        assert cloud.paths == ["/X/new.pdf"]
        assert originals() == {}

    def test_invalid_path_before_the_update(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
    ) -> None:
        path = cloud.storage_path("..")
        cloud.stored(Path(settings.ORIGINALS_DIR) / "old.pdf", CONTENT)
        Document.objects.update(storage_path=path)
        FileOperation.objects.update(base_path=fileops.UNKNOWN, base_name="")
        assert fileops.record_baselines()
        assert FileOperation.objects.get().status == Status.IDLE

    def test_source_that_changes_the_content(
        self,
        cloud: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        change_uploads(monkeypatch)
        document = cloud.stored(
            Path(settings.ORIGINALS_DIR) / "a.pdf",
            CONTENT,
            title="a",
        )
        cloud.change(document, storage_path=cloud.storage_path("X/{{ title }}"))
        cloud.work()
        operation = cloud.operation(document)
        assert operation.status == Status.FAILED
        assert "changed the content" in operation.error
        assert cloud.paths == []
        assert list(originals().values()) == [CONTENT]


def change_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    """SharePoint is reported to do this with Office files."""
    upload = DummyAdapter.upload

    def changed(self, folder: str, name: str, file: Path) -> Any:
        item = upload(self, folder, name, file)
        stored = self.backend.files[item.external_id]
        stored.content += b" with metadata"
        return self.stat(item)

    monkeypatch.setattr(DummyAdapter, "upload", changed)


def crash_in(monkeypatch: pytest.MonkeyPatch, name: str, *, after: bool) -> None:
    """The worker is killed before or after the function ``name`` ran."""
    original = getattr(transfers, name)

    def crash(*args: Any, **kwargs: Any) -> Any:
        if after:
            original(*args, **kwargs)
        raise Crash(name)

    monkeypatch.setattr(transfers, name, crash)


STEPS_BETWEEN = [
    "before-fetch",
    "before-upload",
    "after-upload",
    "after:created",
    "before:_switch",
    "after:_switch",
    "before-delete",
    "after-delete",
    "before:finished",
    "after:finished",
]
STEPS_DIRECT = [
    "before-direct",
    "after-direct",
    "before:_use_new_file",
    "before:finished",
]
STEPS_STORE = [
    "before-fetch",
    "after:_copy_file",
    "before:_keep_as_original",
    "before:create_source_path_directory",
    "before:spec_to_json",
    "after:_keep_as_original",
    "before-delete",
    "after-delete",
    "before:finished",
    "after:finished",
    "before:_sort_archive",
]
WAYS = [
    *(("transfer", step) for step in STEPS_BETWEEN),
    *(("direct", step) for step in STEPS_DIRECT),
    *(("store", step) for step in STEPS_STORE),
]


class TestInterrupted:
    """The worker is killed at each step."""

    @pytest.fixture
    def crashed(
        self,
        cloud: Cloud,
        private: Cloud,
        monkeypatch: pytest.MonkeyPatch,
        way: str,
        step: str,
    ) -> Iterator[Document]:
        document = cloud.indexed("/In/a.pdf", CONTENT)
        cloud.sync()
        private.sync()
        CloudAdapter.direct = way == "direct"
        location = "paperless" if way == "store" else "source"
        path = private.storage_path("X/{{ title }}", location)
        cloud.change(document, storage_path=path)
        with monkeypatch.context() as patch:
            when, _, name = step.partition(":")
            if name:
                crash_in(patch, name, after=when == "after")
            else:
                CloudAdapter.hook = crash_at(step)
            with pytest.raises(Crash):
                cloud.work()
        CloudAdapter.hook = None
        return document

    @staticmethod
    def expected(way: str, private: Cloud) -> tuple[str, SourceDrive | None]:
        return ("X/a.pdf", None) if way == "store" else ("/X/a.pdf", private.drive)

    @pytest.mark.parametrize("synced", [False, True])
    @pytest.mark.parametrize(("way", "step"), WAYS)
    def test_finishes_after_a_restart(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        crashed: Document,
        way: str,
        synced: bool,  # noqa: FBT001
    ) -> None:
        everywhere = [content for _, content in contents(cloud, private, originals)]
        assert CONTENT in everywhere
        if synced:  # before the operation continues
            cloud.sync()
            private.sync()
            with cloud.capture(execute=True):
                backlog.feed()
            assert Document.global_objects.count() == Document.objects.count() == 1
        settle(cloud, private)
        operation = cloud.operation(crashed)
        assert operation.status in {Status.DONE, Status.IDLE}, operation.error
        assert_one_file(
            crashed,
            contents(cloud, private, originals),
            *self.expected(way, private),
        )

    @pytest.mark.parametrize(("way", "step"), WAYS)
    def test_old_file_changed_meanwhile(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        crashed: Document,
        way: str,
    ) -> None:
        """The new content is never lost; the sync turns it into a version."""
        old = cloud.backend._by_path("/In/a.pdf")
        if old is None:
            pytest.skip("The old file is gone already")
        done = cloud.operation(crashed).status == Status.DONE
        cloud.backend.modify("/In/a.pdf", b"edited")
        cloud.work()
        assert cloud.backend._by_path("/In/a.pdf").content == b"edited"
        # The copy with the old content was removed again
        assert not done
        assert contents(cloud, private, originals) == [("/In/a.pdf", b"edited")]
        location = cloud.location(crashed)
        assert (location.drive, location.path) == (cloud.drive, "/In/a.pdf")
        operation = cloud.operation(crashed)
        assert operation.status in {Status.RUNNING, Status.QUEUED}
        assert "changed" in operation.error

    @pytest.mark.parametrize(("way", "step"), WAYS)
    def test_trashed_meanwhile(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        crashed: Document,
        way: str,
    ) -> None:
        crashed.refresh_from_db()
        crashed.delete()
        settle(cloud, private)
        assert [c for _, c in contents(cloud, private, originals)] == [CONTENT]
        assert not Document.objects.exists()
        with cloud.capture(execute=True):
            Document.deleted_objects.get(pk=crashed.pk).restore(strict=False)
        settle(cloud, private)
        assert_one_file(
            crashed,
            contents(cloud, private, originals),
            *self.expected(way, private),
        )

    @pytest.mark.parametrize(
        ("way", "step"),
        [("transfer", "before-delete"), ("store", "before-delete")],
    )
    def test_new_file_is_gone(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
        crashed: Document,
        way: str,
    ) -> None:
        """Then the old one is not removed."""
        if way == "store":
            (Path(settings.ORIGINALS_DIR) / "X/a.pdf").unlink()
        else:
            private.backend.delete("/X/a.pdf")
            private.sync()
        cloud.work()
        assert cloud.paths == ["/In/a.pdf"]
        assert cloud.location(crashed).drive == cloud.drive
        settle(cloud, private)
        assert_one_file(
            crashed,
            contents(cloud, private, originals),
            *self.expected(way, private),
        )

    @pytest.mark.parametrize(
        ("way", "step"),
        [("transfer", "before-delete"), ("store", "before-delete")],
    )
    def test_mode_lowered_before_the_old_file_was_removed(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        crashed: Document,
        way: str,
    ) -> None:
        cloud.set_mode("read_only")
        cloud.work()
        assert contents(cloud, private, originals) == [("/In/a.pdf", CONTENT)]
        operation = cloud.operation(crashed)
        assert operation.status == Status.FAILED
        assert "does not allow moving" in operation.error
        cloud.set_mode("move_rename")
        with cloud.capture(execute=True):
            fileops.retry(operation)
        settle(cloud, private)
        assert_one_file(
            crashed,
            contents(cloud, private, originals),
            *self.expected(way, private),
        )

    @pytest.mark.parametrize(
        ("way", "step"),
        [("transfer", "after:_switch"), ("store", "after:_keep_as_original")],
    )
    def test_new_source_removed(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        crashed: Document,
        way: str,
    ) -> None:
        drive = cloud.drive if way == "store" else private.drive
        drive.delete()
        with cloud.capture(execute=True):
            fileops.process()
        crashed.refresh_from_db()
        if way == "store":
            assert cloud.operation(crashed).status == Status.DONE
            assert crashed.filename == "X/a.pdf"
            return
        assert cloud.location(crashed).path == "/In/a.pdf"
        cloud.work()
        operation = cloud.operation(crashed)
        assert operation.status == Status.FAILED
        assert "was removed" in operation.error
        assert cloud.paths == ["/In/a.pdf"]

    @pytest.mark.parametrize(("way", "step"), [("transfer", "after:_switch")])
    def test_old_source_removed(
        self,
        cloud: Cloud,
        private: Cloud,
        crashed: Document,
        way: str,
    ) -> None:
        cloud.drive.delete()
        cloud.work()
        assert cloud.operation(crashed).status == Status.DONE
        assert cloud.location(crashed).drive == private.drive
        assert private.paths == ["/X/a.pdf"]

    @pytest.mark.parametrize(("way", "step"), [("transfer", "before-delete")])
    def test_old_file_moved_by_hand(
        self,
        cloud: Cloud,
        private: Cloud,
        crashed: Document,
        way: str,
    ) -> None:
        """It was taken out of the way of paperless on purpose, so it stays."""
        cloud.backend.move("/In/a.pdf", "/Mine/a.pdf")
        cloud.work()
        assert cloud.operation(crashed).status == Status.DONE
        assert cloud.paths == ["/Mine/a.pdf"]
        assert private.paths == ["/X/a.pdf"]

    @pytest.mark.parametrize(("way", "step"), [("transfer", "before-delete")])
    def test_both_files_changed(
        self,
        cloud: Cloud,
        private: Cloud,
        crashed: Document,
        way: str,
    ) -> None:
        cloud.backend.modify("/In/a.pdf", b"edited old")
        private.backend.modify("/X/a.pdf", b"edited new")
        cloud.work()
        assert cloud.backend._by_path("/In/a.pdf").content == b"edited old"
        assert private.backend._by_path("/X/a.pdf").content == b"edited new"

    @pytest.mark.parametrize(("way", "step"), [("transfer", "after-upload")])
    def test_name_was_used_by_somebody_else(
        self,
        cloud: Cloud,
        private: Cloud,
        crashed: Document,
        way: str,
    ) -> None:
        private.backend.modify("/X/a.pdf", b"not the copy")
        settle(cloud, private)
        assert private.paths == ["/X/a (PPL-1).pdf", "/X/a.pdf"]
        assert cloud.location(crashed).path == "/X/a (PPL-1).pdf"
        assert private.backend._by_path("/X/a.pdf").content == b"not the copy"


class TestMergeInterrupted:
    @pytest.mark.parametrize("step", ["before-delete", "after-delete"])
    @pytest.mark.parametrize("stored", [False, True])
    def test_merge(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        settings: SettingsWrapper,
        step: str,
        stored: bool,  # noqa: FBT001
    ) -> None:
        if stored:
            path = private.storage_path("X/{{ title }}", "paperless")
            keep = cloud.stored(
                Path(settings.ORIGINALS_DIR) / "k.pdf",
                CONTENT,
                title="keep",
            )
            cloud.change(keep, storage_path=path)
        else:
            path = private.storage_path("X/{{ title }}")
            keep = private.indexed("/X/keep.pdf", CONTENT)
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=path)
        CloudAdapter.hook = crash_at(step)
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        settle(cloud, private)
        assert list(Document.objects.all()) == [keep]
        assert [c for _, c in contents(cloud, private, originals)] == [CONTENT]
        assert cloud.paths == []


class TestProblems:
    @pytest.fixture
    def moving(self, cloud: Cloud, private: Cloud) -> Document:
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.change(document, storage_path=private.storage_path("X/{{ title }}"))
        return document

    @staticmethod
    def fail_at(step: str, error: Exception) -> None:
        def hook(current: str, item: Any) -> None:
            if current == step:
                raise error

        CloudAdapter.hook = hook

    @pytest.mark.parametrize("step", ["before-fetch", "before-delete"])
    def test_old_source_down(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
        step: str,
    ) -> None:
        """Other files for the same target go on."""
        other = private.indexed("/b.pdf", b"b")
        cloud.change(other, title="c")

        def hook(current: str, item: Any) -> None:
            if current == step and item.path == "/a.pdf":
                raise SourceUnavailable("offline")

        CloudAdapter.hook = hook
        cloud.work()  # does not raise
        assert "/c.pdf" in private.paths
        operation = cloud.operation(moving)
        assert operation.source_down
        assert operation.not_before > timezone.now()
        assert "offline" in operation.error
        assert cloud.paths == ["/a.pdf"]
        CloudAdapter.hook = None
        with cloud.capture(execute=True):
            fileops.source_available(cloud.drive)
        assert cloud.operation(moving).not_before is None
        cloud.work()
        assert (cloud.paths, private.paths) == ([], ["/X/a.pdf", "/c.pdf"])

    def test_old_source_really_down(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        cloud.backend.available = False
        cloud.work()
        assert cloud.operation(moving).source_down
        assert private.paths == []
        cloud.backend.available = True
        cloud.wake_up()
        cloud.work()
        assert private.paths == ["/X/a.pdf"]

    @pytest.mark.parametrize("step", ["before-upload", "after-upload"])
    def test_new_source_down(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
        originals: Callable,
        step: str,
    ) -> None:
        self.fail_at(step, SourceUnavailable("offline"))
        with pytest.raises(SourceUnavailable):
            cloud.work()
        assert cloud.paths == ["/a.pdf"]
        CloudAdapter.hook = None
        settle(cloud, private)
        assert_one_file(
            moving,
            contents(cloud, private, originals),
            "/X/a.pdf",
            private.drive,
        )

    def test_inactive_old_source(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        self.fail_at("before-delete", FileLocked("open in Word"))
        cloud.work()
        CloudAdapter.hook = None
        SourceDrive.objects.filter(pk=cloud.drive.pk).update(active=False)
        cloud.wake_up()
        cloud.work()
        operation = cloud.operation(moving)
        assert operation.status == Status.RUNNING
        assert "inactive" in operation.error
        assert len(cloud.paths + private.paths) == 2
        SourceDrive.objects.filter(pk=cloud.drive.pk).update(active=True)
        cloud.wake_up()
        cloud.work()
        assert (cloud.paths, private.paths) == ([], ["/X/a.pdf"])

    def test_open_file_is_removed_later(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
        originals: Callable,
    ) -> None:
        cloud.backend.locked.add(cloud.location(moving).external_id)
        cloud.work()
        operation = cloud.operation(moving)
        assert operation.status == Status.RUNNING
        assert operation.old_file["path"] == "/a.pdf"
        # The document uses the new file, and the sync leaves the old one alone
        cloud.sync()
        private.sync()
        with cloud.capture(execute=True):
            backlog.feed()
        assert Document.global_objects.count() == 1
        cloud.backend.locked.clear()
        settle(cloud, private)
        assert_one_file(
            moving,
            contents(cloud, private, originals),
            "/X/a.pdf",
            private.drive,
        )

    @pytest.mark.parametrize("step", ["before-fetch", "before-upload", "before-delete"])
    def test_changed_while_it_moves(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
        step: str,
    ) -> None:
        def hook(current: str, item: Any) -> None:
            if current == step and (item is None or item.path == "/a.pdf"):
                CloudAdapter.hook = None
                cloud.backend.modify("/a.pdf", b"edited")

        CloudAdapter.hook = hook
        cloud.work()
        assert cloud.backend._by_path("/a.pdf").content == b"edited"
        assert private.paths == []
        location = cloud.location(moving)
        assert (location.drive, location.path) == (cloud.drive, "/a.pdf")
        operation = cloud.operation(moving)
        assert operation.status in {Status.QUEUED, Status.RUNNING}
        # Synced and indexed again, it moves with the new content
        item = cloud.backend.item(cloud.backend._by_path("/a.pdf"))
        DocumentLocation.objects.update(
            etag=item.etag,
            ctag=item.ctag,
            size=item.size,
            sha256=item.sha256,
            modified=item.modified,
        )
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == []
        assert private.backend._by_path("/X/a.pdf").content == b"edited"

    def test_moved_by_hand_before(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        cloud.backend.move("/a.pdf", "/Other/a.pdf")
        cloud.work()
        assert (cloud.paths, private.paths) == ([], ["/X/a.pdf"])

    def test_file_is_gone(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        cloud.backend.delete("/a.pdf")
        cloud.work()
        assert "not in its place" in cloud.operation(moving).error
        assert private.paths == []
        cloud.sync()
        assert not Document.objects.exists()

    def test_refused_by_the_target(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        self.fail_at("before-upload", OperationRefused("The name is not allowed."))
        cloud.work()
        operation = cloud.operation(moving)
        assert operation.status == Status.FAILED
        assert "not allowed" in operation.error
        assert (cloud.paths, private.paths) == (["/a.pdf"], [])

    def test_source_that_changes_the_content(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        change_uploads(monkeypatch)
        cloud.work()
        operation = cloud.operation(moving)
        assert operation.status == Status.FAILED
        assert "changed the content" in operation.error
        assert (cloud.paths, private.paths) == (["/a.pdf"], [])
        assert cloud.location(moving).drive == cloud.drive

    def test_copy_that_cannot_be_removed(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        """Then it is a file of its own, like one that somebody copied."""

        def hook(step: str, item: Any) -> None:
            if step == "before-delete":
                cloud.backend.modify("/a.pdf", b"edited")
            if step == "before-discard":
                raise OperationRefused("no")

        CloudAdapter.hook = hook
        cloud.work()
        assert cloud.backend._by_path("/a.pdf").content == b"edited"
        assert private.backend._by_path("/X/a.pdf").content == CONTENT
        assert cloud.location(moving).drive == cloud.drive

    def test_other_target_before_it_starts(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
        originals: Callable,
    ) -> None:
        with cloud.capture(execute=True):
            fileops.dispatch()
        cloud.change(moving, storage_path=cloud.storage_path("P/a", "paperless"))
        cloud.work()
        cloud.work()
        assert (cloud.paths, private.paths) == ([], [])
        assert originals() == {"P/a.pdf": CONTENT}

    def test_sync_missed_the_file(
        self,
        cloud: Cloud,
        private: Cloud,
        moving: Document,
    ) -> None:
        """While it is on its way, a deletion is not believed."""
        CloudAdapter.direct = True
        CloudAdapter.hook = crash_at("after-direct")
        with pytest.raises(Crash):
            cloud.work()
        CloudAdapter.hook = None
        location = cloud.location(moving)
        adapter = cloud.drive.get_adapter()
        assert fileops.protects(location, adapter)
        private.backend.available = False
        assert fileops.protects(location, adapter)
        private.backend.available = True
        private.backend.delete("/X/a.pdf")
        assert not fileops.protects(location, adapter)


class TestNotAtomicWithinASource:
    """A folder of the source is on another file system."""

    @pytest.fixture(autouse=True)
    def _other_file_system(
        self,
        cloud: Cloud,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def move(self, item: Any, folder: str, name: str) -> Any:
            raise NotAtomic("other file system")

        monkeypatch.setattr(CloudAdapter, "move", move)

    @pytest.mark.parametrize("step", [None, *STEPS_BETWEEN])
    def test_copies_and_deletes(
        self,
        cloud: Cloud,
        private: Cloud,
        originals: Callable,
        monkeypatch: pytest.MonkeyPatch,
        step: str | None,
    ) -> None:
        document = cloud.indexed("/a.pdf", CONTENT)
        cloud.sync()
        cloud.change(document, storage_path=cloud.storage_path("X/{{ title }}"))
        if step is not None:
            with monkeypatch.context() as patch, pytest.raises(Crash):
                when, _, name = step.partition(":")
                if name:
                    crash_in(patch, name, after=when == "after")
                else:
                    CloudAdapter.hook = crash_at(step)
                cloud.work()
            CloudAdapter.hook = None
            cloud.sync()
        settle(cloud, private)
        if step is None:
            assert cloud.operation(document).kind == Kind.MOVE
        assert_one_file(
            document,
            contents(cloud, private, originals),
            "/X/a.pdf",
            cloud.drive,
        )


def test_sync_state_of_both_sources_wakes_the_operation(
    cloud: Cloud,
    private: Cloud,
) -> None:
    document = cloud.indexed("/a.pdf", CONTENT)
    cloud.change(document, storage_path=private.storage_path("a"))
    FileOperation.objects.update(
        status=Status.QUEUED,
        source_down=True,
        not_before=timezone.now() + datetime.timedelta(hours=1),
    )
    SyncState.objects.all().delete()
    with cloud.capture(execute=True):
        fileops.source_available(cloud.drive)
    assert not cloud.operation(document).source_down
