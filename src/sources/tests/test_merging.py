"""Moving a file next to an identical one: only one is kept (#187, #191)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import Group
from django.utils import timezone
from guardian.shortcuts import assign_perm

from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentType
from documents.models import Note
from documents.models import Tag
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import fileops
from sources import merging
from sources.exceptions import SourceUnavailable
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PathRule
from sources.models import PendingItem
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.cloud import Crash
from sources.testing.cloud import crash_at

if TYPE_CHECKING:
    from pathlib import Path

Status = FileOperation.Status
Type = CustomField.FieldDataType
SAME = b"the same content"


@pytest.fixture
def keep(cloud: Cloud) -> Document:
    """The document of the file that is in the target folder already."""
    return cloud.indexed("/Target/first.pdf", SAME)


@pytest.fixture
def moved(cloud: Cloud, keep: Document) -> Document:
    return cloud.indexed("/Inbox/second.pdf", SAME)


def move(cloud: Cloud, document: Document) -> None:
    cloud.change(document, storage_path=cloud.storage_path("Target/{{ title }}"))
    cloud.work()


def assert_merged(cloud: Cloud, keep: Document, moved: Document) -> None:
    assert cloud.paths == ["/Target/first.pdf"]
    assert list(Document.objects.all()) == [keep]
    assert list(Document.deleted_objects.all()) == [moved]
    operation = cloud.operation(moved)
    assert operation.status == Status.DONE, operation.error
    assert operation.merged_into == keep.pk
    assert operation.old_path == "/Inbox/second.pdf"
    # The document in the trash has no connection to a file any more
    location = cloud.location(moved)
    assert location.status == DocumentLocation.Status.DELETED
    assert location.sha256 == ""
    assert cloud.location(keep).path == "/Target/first.pdf"
    # and the sync neither brings it back nor touches the other
    assert cloud.sync().status == "ok"
    assert not PendingItem.objects.exists()
    assert list(Document.objects.all()) == [keep]
    # nor does emptying the trash
    Document.deleted_objects.get().hard_delete()
    cloud.sync()
    assert cloud.paths == ["/Target/first.pdf"]
    assert list(Document.objects.all()) == [keep]


def assert_both_kept(cloud: Cloud) -> None:
    assert cloud.paths == ["/Target/first.pdf", "/Target/second.pdf"]
    assert Document.objects.count() == 2


class TestOneFileRemains:
    def test_merged(self, cloud: Cloud, keep: Document, moved: Document) -> None:
        cloud.sync()
        move(cloud, moved)
        assert_merged(cloud, keep, moved)

    def test_same_name(self, cloud: Cloud, keep: Document, moved: Document) -> None:
        cloud.change(
            moved,
            title="first",
            storage_path=cloud.storage_path("Target/{{ title }}"),
        )
        cloud.work()
        assert cloud.paths == ["/Target/first.pdf"]
        assert Document.objects.get() == keep

    def test_copies_put_there_by_hand_stay(self, cloud: Cloud, keep: Document) -> None:
        copy = cloud.indexed("/Target/copy.pdf", SAME)
        cloud.change(copy, title="renamed")
        cloud.work()
        assert cloud.paths == ["/Target/first.pdf", "/Target/renamed.pdf"]
        assert Document.objects.count() == 2

    def test_same_size_but_other_content(self, cloud: Cloud, keep: Document) -> None:
        other = cloud.indexed("/Inbox/second.pdf", SAME[::-1])
        move(cloud, other)
        assert_both_kept(cloud)

    def test_upload(
        self,
        cloud: Cloud,
        keep: Document,
        paperless_dirs,
    ) -> None:
        stored: Path = paperless_dirs.originals_dir / "0000001.pdf"
        document = cloud.stored(stored, SAME, title="scan")
        move(cloud, document)
        assert cloud.paths == ["/Target/first.pdf"]
        assert Document.objects.get() == keep
        trashed = Document.deleted_objects.get()
        assert trashed == document
        # Its original stays in paperless until the trash is emptied
        assert trashed.source_path.read_bytes() == SAME


class TestBothFilesRemain:
    def test_other_owner(self, cloud: Cloud, keep: Document, moved: Document) -> None:
        Document.objects.filter(pk=moved.pk).update(owner=UserFactory())
        move(cloud, moved)
        assert_both_kept(cloud)

    def test_other_permissions(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        assign_perm("view_document", Group.objects.create(name="g"), keep)
        move(cloud, moved)
        assert_both_kept(cloud)

    def test_same_permissions(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        group = Group.objects.create(name="g")
        for document in (keep, moved):
            assign_perm("view_document", group, document)
        move(cloud, moved)
        assert cloud.paths == ["/Target/first.pdf"]

    def test_older_versions(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        DocumentFactory(root_document=moved)
        move(cloud, moved)
        assert cloud.paths == ["/Target/first.pdf", "/Target/second.pdf"]

    def test_the_other_is_in_the_trash(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        keep.delete()
        move(cloud, moved)
        assert cloud.paths == ["/Target/first.pdf", "/Target/second.pdf"]
        assert Document.objects.get() == moved

    def test_the_other_is_never_indexed(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf", SAME)
        PathRule.objects.create(
            drive=cloud.drive,
            kind=PathRule.Kind.EXCLUDE,
            expression="/Target/ignored.pdf",
            original="/Target/ignored.pdf",
        )
        cloud.backend.create("/Target/ignored.pdf", SAME)
        move(cloud, document)
        assert cloud.paths == ["/Target/a.pdf", "/Target/ignored.pdf"]


class TestWaiting:
    def test_not_indexed_yet(self, cloud: Cloud) -> None:
        document = cloud.indexed("/Inbox/second.pdf", SAME)
        external_id = cloud.backend.create("/Target/first.pdf", SAME)
        move(cloud, document)
        operation = cloud.operation(document)
        assert operation.status == Status.QUEUED
        assert "not indexed yet" in operation.error
        assert len(cloud.paths) == 2
        # Indexed meanwhile
        other = DocumentFactory(title="first", filename=None)
        item = cloud.backend.item(cloud.backend.files[external_id])
        DocumentLocation.objects.create(
            document=other,
            drive=cloud.drive,
            path=item.path,
            external_id=external_id,
            size=item.size,
            sha256=item.sha256,
        )
        cloud.wake_up()
        cloud.work()
        assert cloud.paths == ["/Target/first.pdf"]
        assert Document.objects.get() == other

    def test_index_is_outdated(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        DocumentLocation.objects.filter(document=keep).update(sha256="0" * 64)
        move(cloud, moved)
        assert cloud.operation(moved).status == Status.QUEUED
        assert len(cloud.paths) == 2


class TestInterrupted:
    @pytest.mark.parametrize("synced", [False, True])
    @pytest.mark.parametrize("step", ["before-delete", "after-delete"])
    def test_crash(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
        step: str,
        synced: bool,  # noqa: FBT001
    ) -> None:
        cloud.sync()
        CloudAdapter.hook = crash_at(step)
        with pytest.raises(Crash):
            move(cloud, moved)
        CloudAdapter.hook = None
        if synced:
            cloud.sync()
            assert Document.objects.count() == 2
        cloud.work()
        assert_merged(cloud, keep, moved)

    def test_the_other_file_disappeared(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        """Never delete the last copy."""
        cloud.sync()
        CloudAdapter.hook = crash_at("before-delete")
        with pytest.raises(Crash):
            move(cloud, moved)
        CloudAdapter.hook = None
        cloud.backend.delete("/Target/first.pdf")
        cloud.work()
        assert cloud.paths == ["/Target/second.pdf"]
        assert cloud.location(moved).path == "/Target/second.pdf"

    @pytest.mark.parametrize("which", ["keep", "moved"])
    def test_changed_after_the_crash(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
        which: str,
    ) -> None:
        CloudAdapter.hook = crash_at("before-delete")
        with pytest.raises(Crash):
            move(cloud, moved)
        CloudAdapter.hook = None
        path = "/Target/first.pdf" if which == "keep" else "/Inbox/second.pdf"
        cloud.backend.modify(path, b"edited")
        cloud.work()
        contents = [f.content for f in cloud.backend.files.values()]
        assert sorted(contents) == sorted([b"edited", SAME])
        assert Document.objects.count() == 2

    def test_the_other_document_was_trashed(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        CloudAdapter.hook = crash_at("before-delete")
        with pytest.raises(Crash):
            move(cloud, moved)
        CloudAdapter.hook = None
        keep.delete()
        cloud.work()
        assert Document.objects.get() == moved
        assert cloud.paths == ["/Target/first.pdf", "/Target/second.pdf"]

    def test_offline_after_the_delete(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        def hook(step: str, item) -> None:
            if step == "after-delete":
                CloudAdapter.hook = None
                raise SourceUnavailable("connection lost")

        CloudAdapter.hook = hook
        with pytest.raises(SourceUnavailable):
            move(cloud, moved)
        assert cloud.operation(moved).status == Status.RUNNING
        cloud.sync()
        cloud.work()
        assert_merged(cloud, keep, moved)


class TestMergedValues:
    def merge(self, cloud: Cloud, moved: Document) -> None:
        move(cloud, moved)
        assert Document.objects.count() == 1

    def test_missing_values_are_added(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        user = UserFactory()
        common, extra = (Tag.objects.create(name=n) for n in ("common", "extra"))
        keep.tags.add(common)
        moved.tags.add(common, extra)
        Note.objects.create(document=keep, note="same", user=user)
        Note.objects.create(document=moved, note="same", user=user)
        written = timezone.now() - timezone.timedelta(days=3)
        Note.objects.create(document=moved, note="new", user=user, created=written)
        Document.objects.filter(pk=moved.pk).update(
            correspondent=Correspondent.objects.create(name="C"),
            document_type=DocumentType.objects.create(name="T"),
            archive_serial_number=7,
        )
        self.merge(cloud, moved)
        keep.refresh_from_db()
        assert keep.title == "first"
        assert set(keep.tags.all()) == {common, extra}
        assert sorted(keep.notes.values_list("note", flat=True)) == ["new", "same"]
        assert keep.notes.get(note="new").created == written
        assert keep.correspondent.name == "C"
        assert keep.document_type.name == "T"
        assert keep.archive_serial_number == 7
        assert Document.deleted_objects.get().archive_serial_number is None
        # The new values start no operation for the remaining file
        assert cloud.operation(keep).status == Status.IDLE
        assert keep.storage_path is None

    def test_own_values_win(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        own = Correspondent.objects.create(name="own")
        Document.objects.filter(pk=keep.pk).update(
            correspondent=own,
            archive_serial_number=1,
        )
        Document.objects.filter(pk=moved.pk).update(
            correspondent=Correspondent.objects.create(name="other"),
            archive_serial_number=2,
        )
        self.merge(cloud, moved)
        keep.refresh_from_db()
        assert keep.correspondent == own
        assert keep.archive_serial_number == 1
        assert Document.deleted_objects.get().archive_serial_number == 2

    def test_custom_fields(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        def field(name: str, data_type: str = Type.STRING) -> CustomField:
            return CustomField.objects.create(name=name, data_type=data_type)

        both, missing, empty, removed = map(field, ("both", "missing", "empty", "rm"))
        amount = field("amount", Type.MONETARY)

        def value(document: Document, custom: CustomField, **kwargs):
            return CustomFieldInstance.objects.create(
                document=document,
                field=custom,
                **kwargs,
            )

        value(keep, both, value_text="keep")
        value(moved, both, value_text="moved")
        value(moved, missing, value_text="added")
        value(keep, empty, value_text=None)
        value(moved, empty, value_text="filled")
        value(keep, removed, value_text="old").delete()
        value(moved, removed, value_text="again")
        value(moved, amount, value_monetary="EUR12.00")
        self.merge(cloud, moved)
        assert {i.field.name: i.value for i in keep.custom_fields.all()} == {
            "both": "keep",
            "missing": "added",
            "empty": "filled",
            "rm": "again",
            "amount": "EUR12.00",
        }

    def test_document_links(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
    ) -> None:
        links = CustomField.objects.create(name="links", data_type=Type.DOCUMENTLINK)
        third, fourth = DocumentFactory(), DocumentFactory()

        def link(document: Document, *others: Document) -> CustomFieldInstance:
            return CustomFieldInstance.objects.create(
                document=document,
                field=links,
                value_document_ids=[other.pk for other in others],
            )

        own = link(keep, moved, third)
        link(moved, keep, fourth)
        only_moved, both = link(third, moved), link(fourth, moved, keep)
        move(cloud, moved)
        for instance in (own, only_moved, both):
            instance.refresh_from_db()
        assert own.value_document_ids == [third.pk, fourth.pk]
        assert only_moved.value_document_ids == [keep.pk]
        assert both.value_document_ids == [keep.pk]

    def test_audit_log(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
        settings,
    ) -> None:
        from auditlog.models import LogEntry

        settings.AUDIT_LOG_ENABLED = True
        self.merge(cloud, moved)
        changes = LogEntry.objects.values_list("object_id", "changes")
        assert (
            keep.pk,
            {"Merged identical document": ["None", moved.pk]},
        ) in changes
        assert (moved.pk, {"Merged into document": ["None", keep.pk]}) in changes

    def test_index_and_clients_are_told(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sources import tasks

        calls = []
        monkeypatch.setattr(tasks.update_index, "delay", calls.append)
        monkeypatch.setattr(tasks.trash_document, "delay", calls.append)
        self.merge(cloud, moved)
        assert calls == [[keep.pk], moved.pk]


class TestPreview:
    def test_expected_twins(
        self,
        cloud: Cloud,
        keep: Document,
        moved: Document,
        settings,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        other = cloud.indexed("/Inbox/other.pdf", b"different")
        path = cloud.storage_path("Target/{{ title }}")
        for document in (moved, other):
            cloud.change(document, storage_path=path)
        cloud.work()
        plans = fileops.plans(fileops.to_confirm())
        assert merging.expected_twins(plans) == {moved.pk: "/Target/first.pdf"}


@pytest.mark.usefixtures("cloud")
class TestTrashTask:
    def test_removes_from_the_index(self, mocker) -> None:
        from sources.tasks import trash_document

        backend = mocker.patch("documents.search.get_backend").return_value
        manager = mocker.patch("documents.plugins.helpers.DocumentsStatusManager")
        trash_document(5)
        batch = backend.batch_update.return_value.__enter__.return_value
        batch.remove.assert_called_once_with(5)
        manager.return_value.send_documents_deleted.assert_called_once_with([5])
