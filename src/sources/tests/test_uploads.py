"""New uploads going into a source (#45-#48, #191).

Integration tests consume real files through the upstream consumer and upload
them to an in-memory source, then sync it like a real one.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest

from documents import tasks as documents_tasks
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from documents.permissions import get_permission_grantees
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import backlog
from sources import fileops
from sources import tasks
from sources.access import open_original
from sources.consumer import LocationSpec
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PendingItem
from sources.models import SourceAccount
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.cloud import Crash
from sources.testing.cloud import crash_at
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyDrive

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from paperless_testing.dirs import PaperlessDirs

Status = FileOperation.Status
Kind = FileOperation.Kind


@pytest.fixture
def inbox(db: None) -> Tag:
    return Tag.objects.create(name="Inbox", is_inbox_tag=True)


@pytest.fixture
def invoices(cloud: Cloud) -> StoragePath:
    return cloud.storage_path("Invoices/{{ correspondent }}/{{ title }}")


def originals(dirs: PaperlessDirs) -> list[Path]:
    return [p for p in dirs.originals_dir.rglob("*") if p.is_file()]


def upload_file(
    cloud: Cloud,
    source_file: Path,
    dirs: PaperlessDirs,
    *,
    source: DocumentSource = DocumentSource.ApiUpload,
    storage_path: StoragePath | None = None,
) -> Document:
    """Consume ``source_file`` the way an API upload does."""
    copy = dirs.scratch_dir / "upload" / source_file.name
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_file, copy)
    before = set(Document.objects.values_list("pk", flat=True))
    overrides = DocumentMetadataOverrides(
        storage_path_id=storage_path.pk if storage_path else None,
    )
    with cloud.capture(execute=True):
        documents_tasks.consume_file(
            ConsumableDocument(source=source, original_file=copy),
            overrides,
        )
    return Document.objects.exclude(pk__in=before).get()


@pytest.mark.usefixtures("fake_progress_manager")
class TestUpload:
    @pytest.fixture
    def uploaded(
        self,
        cloud: Cloud,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
        inbox: Tag,
        invoices: StoragePath,
    ) -> Document:
        """Classification or a workflow would normally pick the storage path."""
        cloud.set_mode("upload_only")
        return upload_file(
            cloud,
            simple_digital_pdf_file,
            paperless_dirs,
            storage_path=invoices,
        )

    @pytest.fixture
    def target(self, uploaded: Document) -> str:
        return f"/Invoices/none/{uploaded.title}.pdf"

    @pytest.fixture
    def content(self, simple_digital_pdf_file: Path) -> bytes:
        return simple_digital_pdf_file.read_bytes()

    def test_waits_with_the_inbox_tag(
        self,
        cloud: Cloud,
        uploaded: Document,
        paperless_dirs: PaperlessDirs,
        content: bytes,
        target: str,
    ) -> None:
        cloud.work()
        operation = cloud.operation(uploaded)
        assert (operation.kind, operation.status) == (Kind.UPLOAD, Status.WAITING)
        assert fileops.state(operation)["target"] == f"/business{target}"
        assert uploaded.filename
        assert originals(paperless_dirs) == [uploaded.source_path]
        assert not DocumentLocation.objects.exists()
        assert cloud.paths == []
        with open_original(uploaded) as stream:
            assert stream.read() == content

    def test_uploaded_exactly_once(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        paperless_dirs: PaperlessDirs,
        content: bytes,
        target: str,
    ) -> None:
        cloud.remove_tag(uploaded, inbox)
        cloud.work()
        operation = cloud.operation(uploaded)
        assert operation.status == Status.DONE, operation.error
        (stored,) = cloud.backend.files.values()
        assert (stored.path, stored.content) == (target, content)
        uploaded.refresh_from_db()
        assert uploaded.filename is None
        assert originals(paperless_dirs) == []
        location = cloud.location(uploaded)
        assert location.external_id == operation.external_id == stored.external_id
        assert location.path == operation.path == stored.path
        assert location.sha256 == uploaded.checksum
        with open_original(uploaded) as stream:
            assert stream.read() == content
        # Nothing is left to do
        assert fileops.retry(operation) == Status.DONE
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        assert cloud.paths == [target]
        # The sync finds nothing new, also incrementally
        for _ in range(2):
            assert cloud.sync().counts.get("queued", 0) == 0
        assert Document.objects.count() == 1
        assert cloud.operation(uploaded).kind == Kind.UPLOAD

    @pytest.mark.parametrize("mode", ["upload_only", "move_rename"])
    def test_later_changes_follow_the_mode(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        target: str,
        mode: str,
    ) -> None:
        cloud.set_mode(mode)
        cloud.remove_tag(uploaded, inbox)
        cloud.work()
        cloud.change(uploaded, storage_path=cloud.storage_path("Other/{{ title }}"))
        cloud.work()
        if mode == "upload_only":
            assert cloud.operation(uploaded).status == Status.REFUSED
            assert cloud.paths == [target]
        else:
            assert cloud.operation(uploaded).kind == Kind.MOVE
            assert cloud.paths == [f"/Other/{uploaded.title}.pdf"]

    def test_shared_with_the_owner_of_the_source(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        indexed = []
        monkeypatch.setattr(tasks.update_index, "delay", indexed.append)
        uploader = UserFactory(username="uploader")
        owner = UserFactory(username="owner")
        Document.objects.filter(pk=uploaded.pk).update(owner=uploader)
        SourceAccount.objects.update(owner=owner)
        cloud.remove_tag(uploaded, inbox)
        cloud.work()
        uploaded.refresh_from_db()
        assert uploaded.owner == uploader
        grants = get_permission_grantees(Document, [uploaded.pk])[uploaded.pk]
        assert grants["change"]["users"] == [owner.pk]
        assert indexed == [[uploaded.pk]]

    def test_sync_before_the_document_knows(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        """E.g. a webhook arrives while the upload is running."""
        results = []

        def hook(step: str, item) -> None:
            if step == "after-upload":
                results.append(cloud.sync())
                with cloud.capture(execute=True):
                    backlog.feed()

        CloudAdapter.hook = hook
        cloud.remove_tag(uploaded, inbox)
        cloud.work()
        assert results[0].counts["queued"] == 1
        # The new file waited and was not indexed a second time.
        pending = PendingItem.objects.get()
        assert pending.status == PendingItem.Status.PENDING
        assert pending.not_before is not None
        PendingItem.objects.update(not_before=None)
        backlog.feed()
        assert PendingItem.objects.get().status == PendingItem.Status.DONE
        assert DocumentLocation.objects.get().document == uploaded
        assert Document.objects.count() == 1
        assert cloud.operation(uploaded).status == Status.DONE
        assert originals(paperless_dirs) == []
        assert len(cloud.paths) == 1

    def test_offline_source(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        paperless_dirs: PaperlessDirs,
        target: str,
    ) -> None:
        cloud.backend.available = False
        cloud.remove_tag(uploaded, inbox)
        with pytest.raises(SourceUnavailable):
            cloud.work()
        operation = cloud.operation(uploaded)
        assert operation.status == Status.QUEUED
        assert "SourceUnavailable" in operation.error
        assert operation.source_down
        assert originals(paperless_dirs) == [uploaded.source_path]
        cloud.backend.available = True
        cloud.sync()
        cloud.work()
        assert cloud.paths == [target]

    def test_refused_by_the_source(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        mocker,
    ) -> None:
        error = UploadNotSupported("share does not allow uploads")
        mocker.patch.object(CloudAdapter, "upload", side_effect=error)
        cloud.remove_tag(uploaded, inbox)
        cloud.work()
        operation = cloud.operation(uploaded)
        assert operation.status == Status.FAILED
        assert "does not allow" in operation.error
        uploaded.refresh_from_db()
        assert uploaded.filename

    @pytest.mark.parametrize("mode", ["upload_only", "move_rename"])
    def test_name_conflict_never_overwrites(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        target: str,
        mode: str,
    ) -> None:
        cloud.set_mode(mode)
        cloud.backend.create(target, b"user's own file")
        cloud.remove_tag(uploaded, inbox)
        cloud.work()
        renamed = f"/Invoices/none/{uploaded.title} (PPL-1).pdf"
        assert cloud.paths == sorted([target, renamed])
        assert cloud.backend._by_path(target).content == b"user's own file"
        assert cloud.location(uploaded).path == renamed

    @pytest.mark.parametrize("synced", [False, True])
    @pytest.mark.parametrize("step", ["before-upload", "after-upload", "recorded"])
    def test_crash(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        paperless_dirs: PaperlessDirs,
        target: str,
        step: str,
        synced: bool,  # noqa: FBT001
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cloud.sync()
        cloud.remove_tag(uploaded, inbox)
        with monkeypatch.context() as patch, pytest.raises(Crash):
            if step == "recorded":

                def crash(*args, **kwargs) -> None:
                    raise Crash

                patch.setattr(fileops, "switch_over", crash)
            else:
                CloudAdapter.hook = crash_at(step)
            cloud.work()
        CloudAdapter.hook = None
        assert cloud.operation(uploaded).status == Status.RUNNING
        assert originals(paperless_dirs) == [uploaded.source_path]
        if synced:
            cloud.sync()
            with cloud.capture(execute=True):
                backlog.feed()
            assert Document.objects.count() == 1
        cloud.work()
        assert cloud.operation(uploaded).status == Status.DONE
        assert cloud.paths == [target]
        assert originals(paperless_dirs) == []
        PendingItem.objects.update(not_before=None)
        with cloud.capture(execute=True):
            backlog.feed()
        assert Document.objects.count() == 1
        assert DocumentLocation.objects.count() == 1

    def running(self, cloud: Cloud, uploaded: Document, **values) -> FileOperation:
        """An upload of ``/Invoices/scan.pdf`` that was interrupted."""
        Document.tags.through.objects.all().delete()  # without signals
        values = {
            "status": Status.RUNNING,
            "drive": cloud.drive,
            "folder": "/Invoices",
            "file_name": "scan.pdf",
            "path": "/Invoices/scan.pdf",
            **values,
        }
        FileOperation.objects.update(**values)
        return FileOperation.objects.get()

    def test_recorded_file_moved_by_the_user(
        self,
        cloud: Cloud,
        uploaded: Document,
        content: bytes,
    ) -> None:
        """The file ID was stored: its place does not matter."""
        external_id = cloud.backend.create("/Moved/by user.pdf", content)
        self.running(cloud, uploaded, external_id=external_id)
        cloud.work()
        assert cloud.paths == ["/Moved/by user.pdf"]
        assert cloud.location(uploaded).external_id == external_id

    def test_recorded_file_changed_by_the_user(
        self,
        cloud: Cloud,
        uploaded: Document,
        target: str,
    ) -> None:
        """Nothing was compared yet, so the original is not given up for it."""
        external_id = cloud.backend.create("/Moved/by user.pdf", b"changed")
        self.running(cloud, uploaded, external_id=external_id)
        cloud.work()
        cloud.work()
        assert cloud.paths == sorted([target, "/Moved/by user.pdf"])
        assert cloud.backend._by_path("/Moved/by user.pdf").content == b"changed"
        assert cloud.location(uploaded).path == target

    def test_recorded_file_that_is_gone_is_uploaded_again(
        self,
        cloud: Cloud,
        uploaded: Document,
        target: str,
    ) -> None:
        self.running(cloud, uploaded, external_id="deleted")
        cloud.work()
        cloud.work()
        assert cloud.paths == [target]

    @pytest.mark.parametrize(
        "path",
        ["/Elsewhere/scan.pdf", "/Invoices/other.pdf", "/Invoices/Sub/scan.pdf"],
    )
    def test_identical_files_elsewhere_are_not_the_upload(
        self,
        cloud: Cloud,
        uploaded: Document,
        content: bytes,
        path: str,
        target: str,
    ) -> None:
        cloud.backend.create(path, content)
        self.running(cloud, uploaded)
        cloud.work()
        cloud.work()
        assert cloud.paths == sorted([path, target])
        assert cloud.location(uploaded).path == target

    @pytest.mark.parametrize("result", ["skipped", "offline", "restart"])
    def test_recovery_needs_a_complete_sync(
        self,
        cloud: Cloud,
        uploaded: Document,
        mocker,
        result: str,
    ) -> None:
        self.running(cloud, uploaded)
        run = mocker.patch("sources.sync.SyncRunner.run")
        run.return_value.status = result
        cloud.work()
        operation = cloud.operation(uploaded)
        assert cloud.paths == []
        assert operation.status == Status.RUNNING
        assert operation.not_before is not None

    def test_mode_changed_after_the_crash(
        self,
        cloud: Cloud,
        uploaded: Document,
    ) -> None:
        self.running(cloud, uploaded)
        cloud.set_mode("read_only")
        cloud.work()
        assert cloud.paths == []
        operation = cloud.operation(uploaded)
        assert operation.status == Status.REFUSED
        assert "read only" in operation.error
        # Allowing it later uploads nothing by itself
        cloud.set_mode("upload_only")
        with cloud.capture(execute=True):
            fileops.process()
        cloud.work()
        assert cloud.paths == []
        fileops.retry(operation)
        cloud.work()
        assert len(cloud.paths) == 1

    def test_trashed_before_the_upload(
        self,
        cloud: Cloud,
        uploaded: Document,
        inbox: Tag,
        target: str,
    ) -> None:
        cloud.remove_tag(uploaded, inbox)
        fileops.dispatch()
        with cloud.capture(execute=True):
            uploaded.delete()
        cloud.work()
        assert cloud.paths == []
        with cloud.capture(execute=True):
            Document.deleted_objects.get().restore(strict=False)
        cloud.work()
        assert cloud.paths == [target]


@pytest.mark.usefixtures("fake_progress_manager")
class TestRegistration:
    def test_sources_switched_off(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        settings.SOURCES_ENABLED = False
        document = upload_file(cloud, simple_digital_pdf_file, paperless_dirs)
        assert not FileOperation.objects.exists()
        assert document.filename

    @pytest.mark.parametrize(
        "source",
        [
            DocumentSource.ApiUpload,
            DocumentSource.ConsumeFolder,
            DocumentSource.MailFetch,
        ],
    )
    def test_every_upload_is_registered(
        self,
        cloud: Cloud,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
        source: DocumentSource,
    ) -> None:
        document = upload_file(
            cloud,
            simple_digital_pdf_file,
            paperless_dirs,
            source=source,
        )
        operation = cloud.operation(document)
        assert (operation.kind, operation.status) == (Kind.UPLOAD, Status.IDLE)
        assert fileops.state(operation) is None
        # A storage path that is assigned later counts, whatever the origin
        cloud.change(document, storage_path=cloud.storage_path("S/{{ title }}"))
        cloud.work()
        assert cloud.paths == [f"/S/{document.title}.pdf"]

    def test_default_path_only_counts_for_new_uploads(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        other = upload_file(cloud, simple_digital_pdf_file, paperless_dirs)
        settings.SOURCES_UPLOAD_DEFAULT_PATH = "business/Scans/{{ title }}"
        cloud.change(other, title="Other")
        document = upload_file(cloud, simple_digital_pdf_file, paperless_dirs)
        cloud.work()
        assert cloud.paths == [f"/Scans/{document.title}.pdf"]

    def test_indexed_files_are_no_uploads(
        self,
        cloud: Cloud,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = paperless_dirs.scratch_dir / "borrowed" / "a.pdf"
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(simple_digital_pdf_file, copy)
        location = LocationSpec(drive_id=cloud.drive.pk, path="/a.pdf", external_id="x")
        with cloud.capture(execute=True):
            documents_tasks.consume_file(
                ConsumableDocument(
                    source=DocumentSource.ConsumeFolder,
                    original_file=copy,
                    source_location=location.as_dict(),
                ),
                None,
            )
        operation = FileOperation.objects.get()
        assert (operation.kind, operation.indexing) == (Kind.MOVE, True)

    def test_versions_are_not_registered(self, cloud: Cloud) -> None:
        root = DocumentFactory(filename="a.pdf")
        version = DocumentFactory(filename="b.pdf", root_document=root)
        assert fileops.register_upload(version) is None
        assert fileops.register_upload(root) is not None


class TestStoredCopy:
    def test_only_files_of_paperless_are_removed(
        self,
        paperless_dirs: PaperlessDirs,
        tmp_path: Path,
    ) -> None:
        other = tmp_path / "share" / "a.pdf"
        other.parent.mkdir()
        other.touch()
        fileops.remove_stored_copy(other)
        fileops.remove_stored_copy(paperless_dirs.originals_dir)
        assert other.exists()
        assert paperless_dirs.originals_dir.exists()


class TestCanUpload:
    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("read_only", False),
            ("upload_only", True),
            ("move_rename", True),
            ("move_rename_delete", True),
            ("bogus", False),
        ],
    )
    def test_follows_mode_and_capabilities(
        self,
        mode: str,
        expected: bool,  # noqa: FBT001
    ) -> None:
        assert DummyAdapter(DummyDrive(mode=mode)).can_upload() is expected
        assert DummyAdapter(object()).can_upload() is False  # no mode at all
