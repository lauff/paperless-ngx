"""Splitting documents that stand for several files (#188)."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from auditlog.models import LogEntry
from django.db import transaction
from django.utils import timezone

from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentBarcode
from documents.models import DocumentType
from documents.models import Note
from documents.models import ShareLink
from documents.models import StoragePath
from documents.models import Tag
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowTrigger
from documents.permissions import get_permission_grantees
from documents.permissions import set_permissions_for_objects
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import backlog
from sources import splitting
from sources import tasks
from sources.models import DocumentLocation
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.models import SplitProgress
from sources.registry import registry
from sources.sync import SyncRunner
from sources.testing.dummy import DummyAdapter
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from unittest import mock

    from django.contrib.auth.models import User
    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs

pytestmark = pytest.mark.django_db

Status = DocumentLocation.Status


@pytest.fixture(autouse=True)
def _env(settings: Settings, paperless_dirs: PaperlessDirs) -> None:
    settings.SOURCES_ENABLED = True


@pytest.fixture(autouse=True)
def index_task(mocker) -> mock.MagicMock:
    return mocker.patch("sources.tasks.index_split_document.delay")


@pytest.fixture
def drives() -> tuple[SourceDrive, SourceDrive]:
    return SourceDriveFactory(priority=10), SourceDriveFactory(priority=20)


def shared(
    drives: tuple[SourceDrive, ...],
    **fields,
) -> tuple[Document, list[DocumentLocation]]:
    """A document as it was before #188: one location in each drive."""
    fields.setdefault("filename", None)
    document = DocumentFactory(**fields)
    locations = [
        DocumentLocationFactory(
            document=document,
            drive=drive,
            path=f"/{index}/scan {index}.pdf",
            sha256=document.checksum,
        )
        for index, drive in enumerate(drives)
    ]
    return document, locations


def split(document: Document) -> Document:
    """Split a document with two files and return the new one."""
    known = set(Document.global_objects.values_list("pk", flat=True))
    assert splitting.run() == splitting.DONE
    assert not splitting.in_the_way()
    return Document.global_objects.exclude(pk__in=known).get()


class TestWhichFileKeepsTheDocument:
    def test_highest_priority(self, drives) -> None:
        document, (first, second) = shared(drives)
        new = split(document)
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.document == document
        assert second.document == new

    def test_same_priority_oldest_location(self, drives) -> None:
        drive = drives[0]
        document, (first, second, third) = shared((drive, drive, drive))
        assert splitting.run() == splitting.DONE
        assert Document.objects.count() == 3
        for location in (first, second, third):
            location.refresh_from_db()
        assert first.document == document
        assert len({first.document_id, second.document_id, third.document_id}) == 3

    def test_active_source_before_paused_one(self, drives) -> None:
        document, (first, _second) = shared(drives)
        SourceDrive.objects.filter(pk=drives[0].pk).update(active=False)
        new = split(document)
        first.refresh_from_db()
        assert first.document == new

    def test_file_stored_by_paperless(self, drives) -> None:
        document, locations = shared(drives, filename="0000001.pdf")
        assert splitting.run() == splitting.DONE
        document.refresh_from_db()
        assert document.filename == "0000001.pdf"
        assert not document.source_locations.exists()
        for location in locations:
            location.refresh_from_db()
            assert location.document != document
            assert not location.document.filename
        assert SplitProgress.objects.get().total == 2

    def test_deleted_files_get_no_document(self, drives) -> None:
        _document, (first, _second) = shared(drives)
        DocumentLocation.objects.filter(pk=first.pk).update(status=Status.DELETED)
        assert not splitting.in_the_way()
        assert splitting.run() == splitting.NOTHING
        assert Document.objects.count() == 1

    def test_unreachable_files_count(self, drives) -> None:
        document, (_, second) = shared(drives)
        DocumentLocation.objects.filter(pk=second.pk).update(
            status=Status.UNREACHABLE,
        )
        new = split(document)
        assert new.source_locations.get().status == Status.UNREACHABLE

    def test_ordinary_documents_are_left_alone(self, drives) -> None:
        DocumentFactory(filename="0000001.pdf")
        shared(drives[:1])
        assert not splitting.in_the_way()
        assert splitting.run() == splitting.NOTHING
        assert Document.objects.count() == 2
        assert not SplitProgress.objects.exists()


class TestCopiedData:
    def test_fields(self, drives) -> None:
        added = timezone.now() - datetime.timedelta(days=400)
        document, _ = shared(
            drives,
            title="Rental contract",
            content="Text",
            correspondent=Correspondent.objects.create(name="Landlord"),
            document_type=DocumentType.objects.create(name="Contract"),
            storage_path=StoragePath.objects.create(name="Home", path="{{ title }}"),
            created=datetime.date(2020, 1, 2),
            page_count=3,
            archive_serial_number=42,
        )
        Document.objects.filter(pk=document.pk).update(added=added)
        new = split(document)
        document.refresh_from_db()
        for name in (
            "title",
            "content",
            "correspondent",
            "document_type",
            "storage_path",
            "created",
            "added",
            "page_count",
            "checksum",
            "mime_type",
        ):
            assert getattr(new, name) == getattr(document, name), name
        assert new.original_filename == "scan 1.pdf"
        assert new.filename is None
        assert new.archive_serial_number is None
        assert document.archive_serial_number == 42

    def test_every_field_is_covered(self) -> None:
        """A new upstream field must be copied on purpose."""
        names = {field.name for field in Document._meta.concrete_fields}
        assert names >= splitting.CONTENT_FIELDS | splitting.OWN_FIELDS
        assert names - splitting.CONTENT_FIELDS - splitting.OWN_FIELDS == {
            "added",
            "content_length",
            "correspondent",
            "created",
            "document_type",
            "modified",
            "owner",
            "storage_path",
            "title",
        }

    def test_tags_notes_and_barcodes(self, drives) -> None:
        document, _ = shared(drives)
        inbox = Tag.objects.create(name="Inbox", is_inbox_tag=True)
        document.tags.add(inbox, Tag.objects.create(name="Home"))
        author = UserFactory()
        written = timezone.now() - datetime.timedelta(days=10)
        note = Note.objects.create(document=document, note="Hello", user=author)
        Note.objects.filter(pk=note.pk).update(created=written)
        removed = Note.objects.create(document=document, note="Deleted")
        removed.delete()
        DocumentBarcode.objects.create(document=document, page=2, value="ABC")

        new = split(document)

        assert {tag.name for tag in new.tags.all()} == {"Inbox", "Home"}
        copy = Note.objects.get(document=new)
        assert (copy.note, copy.user, copy.created) == ("Hello", author, written)
        assert Note.objects.get(document=document) == note
        barcode = new.barcodes.get()
        assert (barcode.page, barcode.value) == (2, "ABC")

    def test_custom_fields(self, drives) -> None:
        document, _ = shared(drives)
        types = CustomField.FieldDataType
        text = CustomField.objects.create(name="Text", data_type=types.STRING)
        amount = CustomField.objects.create(name="Amount", data_type=types.MONETARY)
        CustomFieldInstance.objects.create(
            document=document,
            field=text,
            value_text="value",
        )
        CustomFieldInstance.objects.create(
            document=document,
            field=amount,
            value_monetary="EUR12.50",
        )
        new = split(document)
        assert {i.field.name: i.value for i in new.custom_fields.all()} == {
            "Text": "value",
            "Amount": "EUR12.50",
        }
        assert document.custom_fields.count() == 2

    def test_document_links_have_a_counterpart(self, drives) -> None:
        document, _ = shared(drives)
        other = DocumentFactory()
        field = CustomField.objects.create(
            name="Related",
            data_type=CustomField.FieldDataType.DOCUMENTLINK,
        )
        CustomFieldInstance.objects.create(
            document=document,
            field=field,
            value_document_ids=[other.pk],
        )
        CustomFieldInstance.objects.create(
            document=other,
            field=field,
            value_document_ids=[document.pk],
        )
        new = split(document)
        assert new.custom_fields.get().value == [other.pk]
        assert other.custom_fields.get().value == [document.pk, new.pk]

    def test_stays_with_the_original(self, drives) -> None:
        document, _ = shared(drives)
        link = ShareLink.objects.create(document=document, slug="abc")
        entry = LogEntry.objects.log_create(
            document,
            force_log=True,
            action=LogEntry.Action.UPDATE,
            changes={"title": ["old", "new"]},
        )
        new = split(document)
        assert list(document.share_links.all()) == [link]
        assert not new.share_links.exists()
        assert entry in LogEntry.objects.get_for_object(document)
        assert entry not in LogEntry.objects.get_for_object(new)

    def test_newest_version_is_the_content(self, drives) -> None:
        document, _ = shared(drives, content="old text")
        DocumentFactory(
            root_document=document,
            version_index=1,
            content="new text",
            checksum="v" * 64,
            mime_type="image/png",
            filename=None,
        )
        new = split(document)
        assert (new.content, new.checksum, new.mime_type) == (
            "new text",
            "v" * 64,
            "image/png",
        )
        assert new.title == document.title
        assert document.versions.count() == 1
        assert not new.versions.exists()


class TestFiles:
    def test_archive_and_thumbnail_are_copied(
        self,
        drives,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        document, _ = shared(
            drives,
            archive_filename="0000001.pdf",
            archive_checksum="a" * 64,
        )
        document.archive_path.parent.mkdir(parents=True, exist_ok=True)
        document.archive_path.write_bytes(b"archive")
        document.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
        document.thumbnail_path.write_bytes(b"thumbnail")
        new = split(document)
        assert new.archive_path != document.archive_path
        assert new.archive_path.read_bytes() == b"archive"
        assert new.archive_checksum == "a" * 64
        assert new.thumbnail_path != document.thumbnail_path
        assert new.thumbnail_path.read_bytes() == b"thumbnail"
        assert document.archive_path.read_bytes() == b"archive"

    def test_missing_files(self, drives) -> None:
        """They were lost before: the split does not make it worse."""
        document, _ = shared(
            drives,
            archive_filename="lost.pdf",
            archive_checksum="a" * 64,
        )
        new = split(document)
        assert not new.has_archive_version
        assert new.archive_checksum is None

    def test_nothing_is_left_of_a_failed_split(
        self,
        drives,
        paperless_dirs: PaperlessDirs,
        mocker,
    ) -> None:
        document, (_, second) = shared(
            drives,
            archive_filename="0000001.pdf",
            archive_checksum="a" * 64,
        )
        document.archive_path.parent.mkdir(parents=True, exist_ok=True)
        document.archive_path.write_bytes(b"archive")
        document.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
        document.thumbnail_path.write_bytes(b"thumbnail")
        mocker.patch("sources.splitting.shutil.copyfile", side_effect=OSError("full"))
        with pytest.raises(OSError, match="full"):
            splitting.run()
        assert Document.objects.get() == document
        second.refresh_from_db()
        assert second.document == document
        assert list(paperless_dirs.archive_dir.rglob("*.pdf")) == [
            document.archive_path,
        ]
        # Works later
        mocker.stopall()
        mocker.patch("sources.tasks.index_split_document.delay")
        assert splitting.run() == splitting.DONE
        assert Document.objects.count() == 2


class TestPermissions:
    def test_those_of_the_source(self, drives) -> None:
        owner, friend, stranger = UserFactory(), UserFactory(), UserFactory()
        account = drives[1].account
        account.permissions_confirmed = True
        account.owner = owner
        account.save()
        set_permissions_for_objects(
            {
                "view": {"users": [friend.pk], "groups": []},
                "change": {"users": [], "groups": []},
            },
            type(account),
            [account.pk],
        )
        document, _ = shared(drives, owner=stranger)
        new = split(document)
        document.refresh_from_db()
        assert document.owner == stranger
        assert new.owner == owner
        grants = get_permission_grantees(Document, [new.pk])[new.pk]
        assert friend.pk in grants["view"]["users"]

    def test_those_of_the_document(self, drives) -> None:
        owner, friend = UserFactory(), UserFactory()
        document, _ = shared(drives, owner=owner)
        set_permissions_for_objects(
            {
                "view": {"users": [friend.pk], "groups": []},
                "change": {"users": [], "groups": []},
            },
            Document,
            [document.pk],
        )
        new = split(document)
        assert new.owner == owner
        grants = get_permission_grantees(Document, [document.pk, new.pk])
        assert grants[new.pk] == grants[document.pk]


class TestTrash:
    def test_document_in_the_trash(self, drives, index_task) -> None:
        document, _ = shared(drives)
        note = Note.objects.create(document=document, note="kept")
        document.delete()
        deleted_at = Document.global_objects.get(pk=document.pk).deleted_at
        new = split(document)
        assert new.deleted_at == deleted_at
        assert not Document.objects.exists()
        location = DocumentLocation.global_objects.get(document=new)
        assert location.deleted_at is not None
        assert location.status == Status.PRESENT
        index_task.assert_not_called()
        # Both can be restored independently
        new.restore(strict=False)
        assert Document.objects.get() == new
        assert Note.objects.get().document == new
        assert DocumentLocation.objects.get() == location
        Document.global_objects.get(pk=document.pk).restore(strict=False)
        assert Note.objects.filter(pk=note.pk).exists()


class TestNoSideEffects:
    def test_no_workflow_and_no_event(
        self,
        drives,
        mocker,
        index_task: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        for kind in WorkflowTrigger.WorkflowTriggerType.values:
            workflow = Workflow.objects.create(name=f"Workflow {kind}")
            workflow.triggers.add(WorkflowTrigger.objects.create(type=kind))
            workflow.actions.add(
                WorkflowAction.objects.create(assign_title="Changed by workflow"),
            )
        document, _ = shared(drives, title="Title")
        document.tags.add(Tag.objects.create(name="Tag"))
        updated = mocker.patch("documents.signals.document_updated.send")
        finished = mocker.patch(
            "documents.signals.document_consumption_finished.send",
        )
        with django_capture_on_commit_callbacks(execute=True):
            new = split(document)
        new.refresh_from_db()
        assert new.title == "Title"
        updated.assert_not_called()
        finished.assert_not_called()
        index_task.assert_called_once_with(new.pk)

    def test_modified_date_of_the_original(self, drives) -> None:
        document, _ = shared(drives)
        document.refresh_from_db()
        modified = document.modified
        split(document)
        document.refresh_from_db()
        assert document.modified == modified

    def test_source_is_not_asked(self, drives, mocker) -> None:
        adapter = mocker.patch("sources.models.SourceDrive.get_adapter")
        document, _ = shared(drives)
        split(document)
        adapter.assert_not_called()


class TestRun:
    def test_progress_and_time_budget(self, drives) -> None:
        for _ in range(3):
            shared(drives)
        assert splitting.run(budget=0) == splitting.CONTINUE
        progress = splitting.progress()
        assert (progress.done, progress.total) == (0, 3)
        assert progress.finished_at is None
        assert splitting.run() == splitting.DONE
        progress = splitting.progress()
        assert (progress.done, progress.total) == (3, 3)
        assert progress.finished_at is not None
        assert Document.objects.count() == 6
        assert splitting.run() == splitting.NOTHING

    def test_continues_after_a_crash(self, drives, mocker) -> None:
        """Each copy is split in its own transaction."""
        for _ in range(3):
            shared(drives)
        original = splitting.split_off
        calls = []

        def crash_at_second(location: DocumentLocation) -> Document:
            calls.append(location)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return original(location)

        patched = mocker.patch.object(splitting, "split_off", crash_at_second)
        with pytest.raises(KeyboardInterrupt):
            splitting.run()
        mocker.stop(patched)
        mocker.patch.object(splitting, "split_off", original)
        assert Document.objects.count() == 4
        assert splitting.in_the_way()
        assert splitting.run() == splitting.DONE
        assert Document.objects.count() == 6
        progress = splitting.progress()
        assert (progress.done, progress.total) == (3, 3)

    def test_interrupted_between_split_and_progress(self, drives, mocker) -> None:
        _document, _ = shared(drives)
        mocker.patch.object(SplitProgress, "save", autospec=True)
        splitting.run()
        assert Document.objects.count() == 2
        assert splitting.run() == splitting.NOTHING
        assert Document.objects.count() == 2

    def test_broken_document_is_skipped(self, drives, mocker) -> None:
        broken, _ = shared(drives)
        fine, _ = shared(drives)
        original = splitting.split_off

        def fails(location: DocumentLocation) -> Document:
            if location.document_id == broken.pk:
                raise ValueError("broken")
            return original(location)

        mocker.patch.object(splitting, "split_off", fails)
        assert splitting.run() == splitting.DONE
        assert not splitting.in_the_way()
        assert broken.source_locations.count() == 2
        assert fine.source_locations.count() == 1
        progress = splitting.progress()
        assert progress.skipped == [broken.pk]
        assert (progress.done, progress.total) == (1, 2)

    def test_only_one_at_a_time(self, drives) -> None:
        shared(drives)
        with splitting._lock().acquire():
            assert splitting.run() == splitting.BUSY
        assert Document.objects.count() == 1

    def test_result_disappears_after_a_while(self, drives) -> None:
        shared(drives)
        splitting.run()
        assert splitting.progress() is not None
        SplitProgress.objects.update(
            finished_at=timezone.now() - splitting.SHOW_RESULT * 2,
        )
        assert splitting.progress() is None

    def test_another_import_starts_a_new_count(self, drives) -> None:
        shared(drives)
        splitting.run()
        shared(drives)
        shared(drives)
        assert splitting.run() == splitting.DONE
        progress = SplitProgress.objects.get()
        assert (progress.done, progress.total) == (2, 2)

    def test_rolled_back_with_the_transaction(self, drives) -> None:
        document, _ = shared(drives)
        location = document.source_locations.last()
        with pytest.raises(RuntimeError), transaction.atomic():
            splitting.split_off(location)
            raise RuntimeError
        assert Document.objects.get() == document


class TestTasks:
    def test_sync_starts_when_done(self, drives, mocker) -> None:
        sync_all = mocker.patch("sources.tasks.sync_all_drives.delay")
        shared(drives)
        assert tasks.split_documents() == splitting.DONE
        sync_all.assert_called_once_with()
        assert tasks.split_documents() == splitting.NOTHING
        sync_all.assert_called_once_with()

    def test_continues_after_the_time_budget(self, drives, mocker) -> None:
        mocker.patch("sources.splitting.run", return_value=splitting.CONTINUE)
        again = mocker.patch("sources.tasks.split_documents.delay")
        tasks.split_documents()
        again.assert_called_once_with()

    def test_periodic_run_resumes_it(self, drives, mocker) -> None:
        mocker.patch("sources.tasks.sync_drive.delay")
        mocker.patch("sources.tasks.feed_backlog.delay")
        resume = mocker.patch("sources.tasks.split_documents.delay")
        tasks.sync_all_drives()
        resume.assert_not_called()
        shared(drives)
        tasks.sync_all_drives()
        resume.assert_called_once_with()

    def test_document_is_added_to_the_indexes(self, mocker) -> None:
        backend = mocker.patch("documents.search.get_backend")
        llm = mocker.patch(
            "documents.signals.handlers.add_or_update_document_in_llm_index",
        )
        document = DocumentFactory(filename=None)
        tasks.index_split_document(document.pk)
        batch = backend.return_value.batch_update.return_value.__enter__.return_value
        batch.add_or_update_ids.assert_called_once_with([document.pk])
        assert llm.call_args.kwargs["document"] == document
        tasks.index_split_document(4711)  # deleted meanwhile
        assert llm.call_count == 1


class TestEverythingElseWaits:
    def test_sync_and_backlog(self, drives) -> None:
        shared(drives)
        item = PendingItem.objects.create(drive=drives[0], key="x", path="/x.pdf")
        assert SyncRunner(drives[0]).run().status == "skipped"
        assert backlog.feed() == 0
        item.refresh_from_db()
        assert item.status == PendingItem.Status.PENDING
        assert item.attempts == 0

    def test_sync_goes_on_afterwards(self, drives, monkeypatch) -> None:
        from sources.testing.dummy import DummyBackend

        monkeypatch.setattr(DummyAdapter, "backend", DummyBackend())
        registry.register(DummyAdapter)
        try:
            shared(drives)
            splitting.run()
            assert SyncRunner(drives[0]).run(raise_errors=True).status == "ok"
        finally:
            registry.unregister(DummyAdapter.type_key)


class TestStatus:
    @pytest.fixture
    def admin(self, rest_api_client: APIClient) -> APIClient:
        user: User = UserFactory(is_superuser=True, is_staff=True)
        rest_api_client.force_authenticate(user)
        return rest_api_client

    def test_admins_see_the_progress(self, drives, admin: APIClient) -> None:
        assert admin.get("/api/sources/status/").json()["splitting"] is None
        shared(drives)
        splitting.run(budget=0)
        data = admin.get("/api/sources/status/").json()["splitting"]
        assert (data["done"], data["total"], data["skipped"]) == (0, 1, 0)
        assert data["finished_at"] is None

    def test_others_do_not(self, drives, rest_api_client: APIClient) -> None:
        shared(drives)
        splitting.run()
        rest_api_client.force_authenticate(UserFactory())
        response = rest_api_client.get("/api/sources/status/")
        assert response.json()["splitting"] is None
