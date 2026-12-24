"""Upload path back to the sources: outbox, target, approval, upload (#45-#48).

Integration tests consume real files through the upstream consumer and upload
them to an in-memory drive (``DummyBackend``) through the regular adapter
interface, then sync that drive like a real source.
"""

from __future__ import annotations

import datetime
import shutil
import uuid
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from rest_framework.test import APIClient

from documents import tasks as documents_tasks
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.models import Correspondent
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from documents.permissions import get_permission_grantees
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import backlog
from sources import outbox
from sources import tasks as sources_tasks
from sources.access import open_original
from sources.consumer import LocationSpec
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported
from sources.models import DocumentLocation
from sources.models import OutboxItem
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import StoragePathTarget
from sources.outbox import TargetError
from sources.outbox import resolve_target
from sources.registry import registry
from sources.sync import SyncRunner
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from paperless_testing.dirs import PaperlessDirs

Status = OutboxItem.Status

BACKENDS: dict[int, DummyBackend] = {}


class OutboxTestAdapter(DummyAdapter):
    """Dummy adapter usable with real ``SourceDrive`` rows."""

    type_key = "outbox-test"
    display_name = "Outbox test"
    #: Set to a callable to run code inside ``upload`` (e.g. a webhook sync).
    during_upload = None
    #: ``False`` simulates a drive or share that does not accept uploads.
    allow_upload = True

    @property
    def backend(self) -> DummyBackend:
        return BACKENDS.setdefault(self.drive.pk, DummyBackend())

    def can_upload(self) -> bool:
        return super().can_upload() and type(self).allow_upload

    def upload(self, folder: str, name: str, file: Path):
        item = super().upload(folder, name, file)
        if type(self).during_upload is not None:
            type(self).during_upload(item)
        return item


@pytest.fixture(autouse=True)
def adapter():
    registry.register(OutboxTestAdapter)
    BACKENDS.clear()
    OutboxTestAdapter.during_upload = None
    OutboxTestAdapter.allow_upload = True
    yield OutboxTestAdapter
    registry.unregister(OutboxTestAdapter.type_key)
    BACKENDS.clear()


@pytest.fixture
def upload_settings(settings: SettingsWrapper) -> SettingsWrapper:
    settings.SOURCES_ENABLED = True
    settings.SOURCES_UPLOAD_DEFAULT_PATH = ""
    return settings


@pytest.fixture
def drive(db: None) -> SourceDrive:
    account = SourceAccount.objects.create(
        adapter_type=OutboxTestAdapter.type_key,
        name="Cloud",
    )
    return SourceDrive.objects.create(
        account=account,
        external_id="cloud",
        name="Business",
        short_name="business",
        mode=SourceDrive.Mode.UPLOAD_ONLY,
    )


@pytest.fixture
def backend(drive: SourceDrive) -> DummyBackend:
    return BACKENDS.setdefault(drive.pk, DummyBackend())


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Run upload tasks synchronously and record them."""
    calls: list[int] = []

    def run_now(item_id: int) -> None:
        calls.append(item_id)
        try:
            sources_tasks.upload_document.apply(args=(item_id,), throw=False)
        except Exception:  # pragma: no cover - surfaced by assertions
            raise

    monkeypatch.setattr(sources_tasks.upload_document, "delay", run_now)
    return calls


@pytest.fixture
def inbox_tag(db: None) -> Tag:
    return Tag.objects.create(name="Inbox", is_inbox_tag=True)


def storage_path(
    path: str,
    drive: SourceDrive | None = None,
    location: str = StoragePathTarget.Location.SOURCE,
) -> StoragePath:
    storage_path = StoragePath.objects.create(name=path, path=path)
    StoragePathTarget.objects.create(
        storage_path=storage_path,
        location=location,
        drive=drive,
    )
    return storage_path


@pytest.fixture
def invoices(drive: SourceDrive) -> StoragePath:
    return storage_path(
        "Invoices/{{ correspondent }}/{{ created_year }}/{{ title }}",
        drive,
    )


def originals(dirs: PaperlessDirs) -> list[Path]:
    return [p for p in dirs.originals_dir.rglob("*") if p.is_file()]


def upload_file(
    source_file: Path,
    dirs: PaperlessDirs,
    *,
    source: DocumentSource = DocumentSource.ApiUpload,
    overrides=None,
    capture=None,
) -> Document:
    """Consume ``source_file`` the way an API upload does."""
    copy = dirs.scratch_dir / "upload" / source_file.name
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_file, copy)
    before = set(Document.objects.values_list("pk", flat=True))
    with capture(execute=True):
        documents_tasks.consume_file(
            ConsumableDocument(source=source, original_file=copy),
            overrides,
        )
    return Document.objects.exclude(pk__in=before).get()


def remove_tag(document: Document, tag: Tag, capture) -> None:
    with capture(execute=True):
        document.tags.remove(tag)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


class TestConf:
    def test_beat_schedule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from paperless.settings import sources as mod

        monkeypatch.setattr(mod, "SOURCES_ENABLED", True)
        monkeypatch.setattr(mod, "SOURCES_UPLOAD_CRON", "*/7 * * * *")
        schedule = mod.parse_sources_beat_schedule("disable")
        entry = schedule["Upload approved documents to sources"]
        assert entry["task"] == "sources.tasks.process_outbox"
        monkeypatch.setattr(mod, "SOURCES_UPLOAD_CRON", "disable")
        assert mod.parse_sources_beat_schedule("disable") == {}
        monkeypatch.setattr(mod, "SOURCES_UPLOAD_CRON", "*/7 * * * *")
        monkeypatch.setattr(mod, "SOURCES_ENABLED", False)
        assert mod.parse_sources_beat_schedule("disable") == {}


# --------------------------------------------------------------------------
# Target (#46)
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("upload_settings")
class TestResolveTarget:
    def test_storage_path_with_correspondent_and_date(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        document = DocumentFactory(
            title="Power bill",
            correspondent=Correspondent.objects.create(name="ACME"),
            storage_path=invoices,
            created=datetime.date(2026, 3, 4),
            mime_type="application/pdf",
        )
        target = resolve_target(document)
        assert target.drive == drive
        assert target.folder == "/Invoices/ACME/2026"
        assert target.name == "Power bill.pdf"
        assert target.display == "/business/Invoices/ACME/2026/Power bill.pdf"

    def test_tags_in_template(self, drive: SourceDrive) -> None:
        path = storage_path("{{ tag_list }}/{{ title }}", drive)
        document = DocumentFactory(title="T", storage_path=path, mime_type="image/png")
        document.tags.add(Tag.objects.create(name="tax"))
        target = resolve_target(document)
        assert target.folder == "/tax"
        assert target.name == "T.png"

    def test_file_in_drive_root(self, drive: SourceDrive) -> None:
        path = storage_path("{{ title }}", drive)
        document = DocumentFactory(
            title="scan",
            storage_path=path,
            mime_type="application/pdf",
        )
        target = resolve_target(document)
        assert (target.folder, target.name) == ("/", "scan.pdf")

    def test_default_path_without_storage_path(
        self,
        drive: SourceDrive,
        upload_settings: SettingsWrapper,
    ) -> None:
        upload_settings.SOURCES_UPLOAD_DEFAULT_PATH = (
            "business/Scans/{{ created_year }}/{{ title }}"
        )
        document = DocumentFactory(
            title="letter",
            created=datetime.date(2025, 1, 2),
            mime_type="application/pdf",
        )
        assert resolve_target(document).path == "/Scans/2025/letter.pdf"

    def test_stays_without_storage_path(self, drive: SourceDrive) -> None:
        assert resolve_target(DocumentFactory()) is None

    def test_stays_with_another_location(self, drive: SourceDrive) -> None:
        """Even if the path starts with a short name: it is only a folder."""
        plain = StoragePath.objects.create(name="P", path="business/{{ title }}")
        assert resolve_target(DocumentFactory(storage_path=plain)) is None
        for location in (
            StoragePathTarget.Location.CURRENT,
            StoragePathTarget.Location.PAPERLESS,
        ):
            path = storage_path(f"business/{location}/x", location=location)
            assert resolve_target(DocumentFactory(storage_path=path)) is None

    def test_removed_source(self, drive: SourceDrive, invoices: StoragePath) -> None:
        document = DocumentFactory(storage_path=invoices)
        drive.delete()
        with pytest.raises(TargetError, match=r"'Business' .* was removed"):
            resolve_target(document)

    def test_read_only(self, drive: SourceDrive, invoices: StoragePath) -> None:
        SourceDrive.objects.update(mode=SourceDrive.Mode.READ_ONLY)
        with pytest.raises(TargetError, match="read only"):
            resolve_target(DocumentFactory(storage_path=invoices))

    def test_missing_write_permission(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
        mocker,
    ) -> None:
        mocker.patch.object(OutboxTestAdapter, "needs_sign_in", return_value=True)
        with pytest.raises(TargetError, match="sign in again"):
            resolve_target(DocumentFactory(storage_path=invoices))

    @pytest.mark.parametrize(
        ("template", "match"),
        [
            ("nowhere/{{ title }}", "no source with the short name 'nowhere'"),
            ("{{ title }}", "no source with the short name 't'"),
            ("business", "needs a file name"),
        ],
    )
    def test_invalid_default_paths(
        self,
        drive: SourceDrive,
        upload_settings: SettingsWrapper,
        template: str,
        match: str,
    ) -> None:
        upload_settings.SOURCES_UPLOAD_DEFAULT_PATH = template
        with pytest.raises(TargetError, match=match):
            resolve_target(DocumentFactory(title="t"))

    def test_inactive_drive(self, drive: SourceDrive, invoices: StoragePath) -> None:
        drive.active = False
        drive.save()
        with pytest.raises(TargetError, match="inactive"):
            resolve_target(DocumentFactory(storage_path=invoices))

    def test_drive_without_uploads(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        OutboxTestAdapter.allow_upload = False
        with pytest.raises(TargetError, match="does not accept files"):
            resolve_target(DocumentFactory(storage_path=invoices))

    def test_unknown_adapter(self, drive: SourceDrive, invoices: StoragePath) -> None:
        SourceAccount.objects.update(adapter_type="gone")
        with pytest.raises(TargetError, match="not available"):
            resolve_target(DocumentFactory(storage_path=invoices))

    def test_excluded_by_path_rules(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        PathRule.objects.create(
            drive=drive,
            kind=PathRule.Kind.INCLUDE,
            expression="/Archive/**",
            original="/Archive/**",
        )
        with pytest.raises(TargetError, match="excluded by the path rules"):
            resolve_target(DocumentFactory(storage_path=invoices, title="x"))

    def test_local_adapter_has_no_uploads(self, db: None) -> None:
        account = SourceAccount.objects.create(adapter_type="local", name="NAS")
        local = SourceDrive.objects.create(
            account=account,
            external_id="/srv/share",
            name="NAS",
            short_name="nas",
            mode=SourceDrive.Mode.UPLOAD_ONLY,
        )
        path = storage_path("{{ title }}", local)
        with pytest.raises(TargetError, match="does not accept files"):
            resolve_target(DocumentFactory(storage_path=path))


# --------------------------------------------------------------------------
# Inbox tag and state machine (#45, #47)
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("upload_settings")
class TestEvaluate:
    def item(self, **kwargs) -> OutboxItem:
        kwargs.setdefault("mime_type", "application/pdf")
        document = DocumentFactory(filename=f"{uuid.uuid4().hex}.pdf", **kwargs)
        return OutboxItem.objects.create(document=document)

    def test_waiting_while_inbox_tag_present(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
        inbox_tag: Tag,
        queued: list[int],
        django_capture_on_commit_callbacks,
    ) -> None:
        item = self.item(storage_path=invoices)
        item.document.tags.add(inbox_tag)
        with django_capture_on_commit_callbacks(execute=False):
            assert outbox.evaluate(item) == Status.WAITING
        item.refresh_from_db()
        assert item.drive == drive
        assert item.approved_at is None
        assert queued == []

    def test_queued_without_inbox_tag(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
        django_capture_on_commit_callbacks,
        mocker,
    ) -> None:
        delay = mocker.patch.object(sources_tasks.upload_document, "delay")
        item = self.item(storage_path=invoices)
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.evaluate(item) == Status.QUEUED
        delay.assert_called_once_with(item.pk)
        item.refresh_from_db()
        assert item.approved_at is not None

    def test_failed_target_is_reported(
        self,
        drive: SourceDrive,
        django_capture_on_commit_callbacks,
    ) -> None:
        path = storage_path("{{ title }}")  # its source was removed
        item = self.item(storage_path=path)
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.evaluate(item) == Status.FAILED
        item.refresh_from_db()
        assert "was removed" in item.error
        assert item.drive is None

    def test_without_target_nothing_happens(self, drive: SourceDrive) -> None:
        item = self.item()
        assert outbox.evaluate(item) == Status.WAITING
        item.refresh_from_db()
        assert item.error == ""
        assert outbox.upload_state(item) is None
        assert outbox.process_outbox() == {}  # not even looked at

    def test_retry_after_the_mode_was_changed(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
        inbox_tag: Tag,
        django_capture_on_commit_callbacks,
        mocker,
    ) -> None:
        delay = mocker.patch.object(sources_tasks.upload_document, "delay")
        SourceDrive.objects.update(mode=SourceDrive.Mode.READ_ONLY)
        item = self.item(storage_path=invoices)
        item.document.tags.add(inbox_tag)
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.evaluate(item) == Status.FAILED
            SourceDrive.objects.update(mode=SourceDrive.Mode.UPLOAD_ONLY)
            assert outbox.retry(item) == Status.WAITING  # never skips the inbox
        delay.assert_not_called()
        with django_capture_on_commit_callbacks(execute=True):
            item.document.tags.clear()
            item.refresh_from_db()
            assert outbox.retry(item) == Status.QUEUED
        delay.assert_called_with(item.pk)

    def test_closed_items_are_not_touched(self, drive: SourceDrive) -> None:
        item = self.item()
        for status in (Status.QUEUED, Status.UPLOADING, Status.DONE):
            OutboxItem.objects.filter(pk=item.pk).update(status=status)
            item.refresh_from_db()
            assert outbox.evaluate(item) == status

    def test_trash_hides_and_restore_keeps_the_item(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        item = self.item(storage_path=invoices)
        document = item.document
        document.delete()
        assert not OutboxItem.objects.exists()
        item = OutboxItem.global_objects.get(pk=item.pk)
        item.document.refresh_from_db()
        assert outbox.evaluate(item) == Status.WAITING
        Document.deleted_objects.get(pk=document.pk).restore(strict=False)
        assert OutboxItem.objects.get(pk=item.pk).status == Status.WAITING

    def test_process_outbox(
        self,
        drive: SourceDrive,
        invoices: StoragePath,
        django_capture_on_commit_callbacks,
        mocker,
    ) -> None:
        delay = mocker.patch.object(sources_tasks.upload_document, "delay")
        ready = self.item(storage_path=invoices)
        broken = self.item(storage_path=storage_path("{{ title }}"))
        self.item()  # stays with paperless
        stuck = self.item(storage_path=invoices)
        OutboxItem.objects.filter(pk=stuck.pk).update(status=Status.UPLOADING)
        done = self.item(storage_path=invoices)
        OutboxItem.objects.filter(pk=done.pk).update(status=Status.DONE)
        with django_capture_on_commit_callbacks(execute=True):
            counts = outbox.process_outbox()
        assert counts == {"queued": 1, "failed": 1, "requeued": 1}
        assert sorted(c.args[0] for c in delay.call_args_list) == sorted(
            [ready.pk, stuck.pk],
        )
        broken.refresh_from_db()
        assert broken.status == Status.FAILED

    def test_tasks_do_nothing_when_disabled(
        self,
        upload_settings: SettingsWrapper,
    ) -> None:
        upload_settings.SOURCES_ENABLED = False
        assert sources_tasks.process_outbox() == {}
        assert sources_tasks.upload_document.apply(args=(1,)).get() == "disabled"


# --------------------------------------------------------------------------
# End to end: consume -> outbox -> approve -> upload -> sync (#45-#48)
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("upload_settings", "fake_progress_manager")
class TestUploadEndToEnd:
    @pytest.fixture
    def uploaded(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
        inbox_tag: Tag,
        drive: SourceDrive,
        queued: list[int],
        invoices: StoragePath,
        django_capture_on_commit_callbacks,
    ) -> Document:
        # Classification or a workflow would normally pick the storage path
        document = upload_file(
            simple_digital_pdf_file,
            paperless_dirs,
            overrides=DocumentMetadataOverrides(storage_path_id=invoices.pk),
            capture=django_capture_on_commit_callbacks,
        )
        document.refresh_from_db()
        return document

    def test_upload_waits_in_outbox(
        self,
        uploaded: Document,
        paperless_dirs: PaperlessDirs,
        backend: DummyBackend,
        inbox_tag: Tag,
        queued: list[int],
        simple_digital_pdf_file: Path,
    ) -> None:
        item = OutboxItem.objects.get(document=uploaded)
        assert item.status == Status.WAITING
        assert inbox_tag in uploaded.tags.all()
        assert uploaded.filename
        assert originals(paperless_dirs) == [uploaded.source_path]
        assert not DocumentLocation.objects.exists()
        assert backend.files == {}
        assert queued == []
        # Download works from the outbox like for any upstream document
        with open_original(uploaded) as stream:
            assert stream.read() == simple_digital_pdf_file.read_bytes()

    def test_approval_uploads_exactly_once(
        self,
        uploaded: Document,
        paperless_dirs: PaperlessDirs,
        backend: DummyBackend,
        inbox_tag: Tag,
        queued: list[int],
        simple_digital_pdf_file: Path,
        django_capture_on_commit_callbacks,
    ) -> None:
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        item = OutboxItem.objects.get(document=uploaded)
        assert item.status == Status.DONE, item.error
        assert len(queued) == 1
        assert len(backend.files) == 1
        (stored,) = backend.files.values()
        year = uploaded.created.year
        assert stored.path == f"/Invoices/none/{year}/{uploaded.title}.pdf"
        assert stored.content == simple_digital_pdf_file.read_bytes()

        uploaded.refresh_from_db()
        assert uploaded.filename is None
        assert originals(paperless_dirs) == []
        location = DocumentLocation.objects.get(document=uploaded)
        assert location.external_id == stored.external_id
        assert location.path == stored.path
        assert location.sha256 == uploaded.checksum
        assert item.external_id == stored.external_id
        # Download now streams from the source
        with open_original(uploaded) as stream:
            assert stream.read() == stored.content

        # Further approvals, document changes and outbox runs do nothing
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.retry(item) == Status.DONE
            outbox.process_outbox()
        assert sources_tasks.upload_document.apply(args=(item.pk,)).get() == "done"
        assert len(backend.files) == 1

    def test_read_only_after_an_interrupted_upload(
        self,
        uploaded: Document,
        backend: DummyBackend,
        drive: SourceDrive,
    ) -> None:
        """The mode counts at the moment of writing."""
        item = OutboxItem.objects.get()
        OutboxItem.objects.filter(pk=item.pk).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="a.pdf",
        )
        SourceDrive.objects.update(mode=SourceDrive.Mode.READ_ONLY)
        assert outbox.upload(item.pk) == "failed"
        assert backend.files == {}
        item.refresh_from_db()
        assert "read only" in item.error

    def test_upload_is_shared_with_the_owner_of_the_source(
        self,
        uploaded: Document,
        drive: SourceDrive,
        inbox_tag: Tag,
        mocker,
        django_capture_on_commit_callbacks,
    ) -> None:
        index = mocker.patch("sources.tasks.update_index.delay")
        uploader = UserFactory(username="uploader")
        owner = UserFactory(username="owner")
        Document.objects.filter(pk=uploaded.pk).update(owner=uploader)
        SourceAccount.objects.filter(pk=drive.account_id).update(owner=owner)
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        uploaded.refresh_from_db()
        assert uploaded.filename is None
        assert uploaded.owner == uploader
        grants = get_permission_grantees(Document, [uploaded.pk])[uploaded.pk]
        assert grants["change"]["users"] == [owner.pk]
        index.assert_called_once_with([uploaded.pk])

    def test_storage_path_change_after_upload_does_nothing(
        self,
        uploaded: Document,
        backend: DummyBackend,
        inbox_tag: Tag,
        queued: list[int],
        django_capture_on_commit_callbacks,
    ) -> None:
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        before = backend.snapshot()
        log_length = len(backend.log)
        other = storage_path("Other/{{ title }}", SourceDrive.objects.get())
        uploaded.refresh_from_db()
        with django_capture_on_commit_callbacks(execute=True):
            uploaded.storage_path = other
            uploaded.title = "renamed"
            uploaded.save()
            uploaded.tags.add(inbox_tag)
            uploaded.tags.remove(inbox_tag)
        with django_capture_on_commit_callbacks(execute=True):
            outbox.process_outbox()
        assert backend.snapshot() == before
        assert len(backend.log) == log_length
        assert len(queued) == 1
        uploaded.refresh_from_db()
        assert uploaded.filename is None

    def test_sync_after_upload_creates_no_new_document(
        self,
        uploaded: Document,
        drive: SourceDrive,
        inbox_tag: Tag,
        django_capture_on_commit_callbacks,
    ) -> None:
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        result = SyncRunner(drive).run(raise_errors=True)
        assert result.status == "ok"
        assert result.counts.get("queued", 0) == 0
        assert Document.objects.count() == 1
        assert DocumentLocation.objects.filter(document=uploaded).count() == 1
        # And again, incrementally
        SyncRunner(drive).run(raise_errors=True)
        assert DocumentLocation.objects.count() == 1

    def test_webhook_sync_before_switch_over(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
        paperless_dirs: PaperlessDirs,
        inbox_tag: Tag,
        django_capture_on_commit_callbacks,
    ) -> None:
        """The sync sees the new file before the upload task switches over."""
        results = []

        def sync_now(item) -> None:
            results.append(SyncRunner(drive).run(raise_errors=True))

        OutboxTestAdapter.during_upload = sync_now
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        assert results[0].counts["queued"] == 1
        # The new file waited for the upload task and was not indexed twice.
        pending = PendingItem.objects.get()
        assert pending.status == PendingItem.Status.PENDING
        assert pending.not_before is not None
        PendingItem.objects.update(not_before=None)
        backlog.feed()
        assert PendingItem.objects.get().status == PendingItem.Status.DONE
        assert Document.objects.count() == 1
        location = DocumentLocation.objects.get()
        assert location.document == uploaded
        assert OutboxItem.objects.get().status == Status.DONE
        uploaded.refresh_from_db()
        assert uploaded.filename is None
        assert originals(paperless_dirs) == []
        assert len(backend.files) == 1

    def test_source_unavailable_keeps_file_and_retries(
        self,
        uploaded: Document,
        backend: DummyBackend,
        paperless_dirs: PaperlessDirs,
        inbox_tag: Tag,
        queued: list[int],
        django_capture_on_commit_callbacks,
    ) -> None:
        backend.available = False
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        item = OutboxItem.objects.get()
        assert item.status == Status.QUEUED
        assert "SourceUnavailable" in item.error
        assert item.attempts == 1
        assert originals(paperless_dirs) == [uploaded.source_path]
        assert backend.files == {}

        backend.available = True
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.process_outbox() == {"requeued": 1}
        item.refresh_from_db()
        assert item.status == Status.DONE
        assert item.attempts == 2
        assert len(backend.files) == 1

    def test_upload_refused_by_source(
        self,
        uploaded: Document,
        backend: DummyBackend,
        inbox_tag: Tag,
        mocker,
        django_capture_on_commit_callbacks,
    ) -> None:
        mocker.patch.object(
            OutboxTestAdapter,
            "upload",
            side_effect=UploadNotSupported("share does not allow uploads"),
        )
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        item = OutboxItem.objects.get()
        assert item.status == Status.FAILED
        assert "does not allow" in item.error
        uploaded.refresh_from_db()
        assert uploaded.filename
        assert backend.files == {}

    def test_name_conflict_never_overwrites(
        self,
        uploaded: Document,
        backend: DummyBackend,
        inbox_tag: Tag,
        django_capture_on_commit_callbacks,
    ) -> None:
        year = uploaded.created.year
        existing = f"/Invoices/none/{year}/{uploaded.title}.pdf"
        backend.create(existing, b"user's own file")
        remove_tag(uploaded, inbox_tag, django_capture_on_commit_callbacks)
        paths = sorted(f.path for f in backend.files.values())
        assert paths == sorted(
            [existing, f"/Invoices/none/{year}/{uploaded.title} (1).pdf"],
        )
        assert backend._by_path(existing).content == b"user's own file"
        assert DocumentLocation.objects.get().path.endswith("(1).pdf")

    def test_crash_after_upload_is_not_uploaded_again(
        self,
        django_capture_on_commit_callbacks,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        """The worker died between upload and switch-over."""
        backend.create("/Invoices/scan.pdf", uploaded.source_path.read_bytes())
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="scan.pdf",
        )
        item = OutboxItem.objects.get()
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.upload(item.pk) == "done"
        item.refresh_from_db()
        assert item.status == Status.DONE
        assert item.path == "/Invoices/scan.pdf"
        assert len(backend.files) == 1
        uploaded.refresh_from_db()
        assert uploaded.filename is None
        assert originals(paperless_dirs) == []

    def test_crash_before_upload_uploads(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
    ) -> None:
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="scan.pdf",
        )
        item = OutboxItem.objects.get()
        assert outbox.upload(item.pk) == "done"
        assert [f.path for f in backend.files.values()] == ["/Invoices/scan.pdf"]

    def test_crash_after_upload_with_recorded_file(
        self,
        django_capture_on_commit_callbacks,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
    ) -> None:
        """The file ID was stored: neither its place nor its content matter."""
        external_id = backend.create("/Moved/by user.pdf", b"changed meanwhile")
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="scan.pdf",
            external_id=external_id,
            path="/Invoices/scan.pdf",
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert outbox.upload(OutboxItem.objects.get().pk) == "done"
        assert len(backend.files) == 1
        assert DocumentLocation.objects.get().external_id == external_id

    def test_recorded_file_that_is_gone_is_uploaded_again(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
    ) -> None:
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="scan.pdf",
            external_id="deleted",
            path="/Invoices/scan.pdf",
        )
        assert outbox.upload(OutboxItem.objects.get().pk) == "done"
        (stored,) = backend.files.values()
        assert OutboxItem.objects.get().external_id == stored.external_id

    @pytest.mark.parametrize(
        "path",
        ["/Elsewhere/scan.pdf", "/Invoices/other.pdf", "/Invoices/Sub/scan.pdf"],
    )
    def test_crash_recovery_ignores_identical_files_elsewhere(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
        path: str,
    ) -> None:
        backend.create(path, uploaded.source_path.read_bytes())
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="scan.pdf",
        )
        assert outbox.upload(OutboxItem.objects.get().pk) == "done"
        assert sorted(f.path for f in backend.files.values()) == sorted(
            [path, "/Invoices/scan.pdf"],
        )
        location = DocumentLocation.objects.get(document=uploaded)
        assert location.path == "/Invoices/scan.pdf"

    def test_crash_recovery_ignores_other_content_at_the_target(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
    ) -> None:
        backend.create("/Invoices/scan.pdf", b"user's own file")
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/Invoices",
            file_name="scan.pdf",
        )
        assert outbox.upload(OutboxItem.objects.get().pk) == "done"
        location = DocumentLocation.objects.get(document=uploaded)
        assert location.path == "/Invoices/scan (1).pdf"
        assert backend._by_path("/Invoices/scan.pdf").content == b"user's own file"

    @pytest.mark.parametrize("result", ["skipped", "offline", "restart"])
    def test_crash_recovery_needs_a_complete_sync(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
        mocker,
        result: str,
    ) -> None:
        OutboxItem.objects.filter(document=uploaded).update(
            status=Status.UPLOADING,
            drive=drive,
            folder="/",
            file_name="a.pdf",
        )
        run = mocker.patch("sources.sync.SyncRunner.run")
        run.return_value.status = result
        item = OutboxItem.objects.get()
        with pytest.raises(outbox.UploadPending):
            outbox.upload(item.pk)
        assert backend.files == {}
        item.refresh_from_db()
        assert item.status == Status.UPLOADING

    def test_waits_until_documents_are_split(
        self,
        uploaded: Document,
        backend: DummyBackend,
        mocker,
    ) -> None:
        mocker.patch("sources.splitting.in_the_way", return_value=True)
        OutboxItem.objects.update(status=Status.QUEUED)
        assert outbox.upload(OutboxItem.objects.get().pk) == "waiting"
        assert backend.files == {}
        assert OutboxItem.objects.get().status == Status.QUEUED

    def test_running_upload_is_not_started_twice(
        self,
        uploaded: Document,
        backend: DummyBackend,
    ) -> None:
        item = OutboxItem.objects.get()
        OutboxItem.objects.filter(pk=item.pk).update(status=Status.QUEUED)
        assert outbox.upload(item.pk) == "waiting"  # still has the inbox tag
        Document.tags.through.objects.all().delete()  # without signals
        OutboxItem.objects.filter(pk=item.pk).update(status=Status.QUEUED)
        with mock.patch.object(
            outbox.FileLock,
            "acquire",
            side_effect=outbox.Timeout("locked"),
        ):
            assert outbox.upload(item.pk) == "busy"
        assert backend.files == {}
        assert outbox.upload(item.pk) == "done"
        assert outbox.upload(item.pk) == "done"
        assert len(backend.files) == 1

    def test_task_retries_pending_and_throttled(self, mocker) -> None:
        from sources.exceptions import Throttled

        retry = mocker.patch.object(
            sources_tasks.upload_document,
            "retry",
            side_effect=RuntimeError("retry"),
        )
        mocker.patch.object(outbox, "upload", side_effect=Throttled(5, "slow"))
        with pytest.raises(RuntimeError):
            sources_tasks.upload_document.run(1)
        assert retry.call_args.kwargs["countdown"] == 5
        mocker.patch.object(outbox, "upload", side_effect=outbox.UploadPending("x"))
        with pytest.raises(RuntimeError):
            sources_tasks.upload_document.run(1)
        assert retry.call_args.kwargs["countdown"] == 60.0
        mocker.patch.object(outbox, "upload", side_effect=SourceUnavailable("down"))
        assert sources_tasks.upload_document.run(1) == "error SourceUnavailable"

    def test_trashed_before_upload(
        self,
        uploaded: Document,
        backend: DummyBackend,
    ) -> None:
        item = OutboxItem.objects.get()
        OutboxItem.objects.filter(pk=item.pk).update(status=Status.QUEUED)
        uploaded.delete()
        assert outbox.upload(item.pk) == "gone"
        assert backend.files == {}

    def test_invalid_target_at_upload_time(
        self,
        uploaded: Document,
        drive: SourceDrive,
        backend: DummyBackend,
    ) -> None:
        item = OutboxItem.objects.get()
        OutboxItem.objects.filter(pk=item.pk).update(status=Status.QUEUED)
        SourceDrive.objects.filter(pk=drive.pk).update(active=False)
        assert outbox.upload(item.pk) == "failed"
        assert backend.files == {}
        assert outbox.upload(item.pk) == "failed"
        assert outbox.upload(10**6) == "gone"


@pytest.mark.django_db
@pytest.mark.usefixtures("upload_settings", "fake_progress_manager")
class TestRegistration:
    def test_uploads_disabled_stay_local(
        self,
        upload_settings: SettingsWrapper,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
        drive: SourceDrive,
        django_capture_on_commit_callbacks,
    ) -> None:
        upload_settings.SOURCES_ENABLED = False
        document = upload_file(
            simple_digital_pdf_file,
            paperless_dirs,
            capture=django_capture_on_commit_callbacks,
        )
        assert not OutboxItem.objects.exists()
        assert document.filename

    @pytest.mark.parametrize(
        "source",
        [
            DocumentSource.ApiUpload,
            DocumentSource.ConsumeFolder,
            DocumentSource.MailFetch,
        ],
    )
    def test_every_upload_source_goes_to_the_outbox(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
        drive: SourceDrive,
        django_capture_on_commit_callbacks,
        source: DocumentSource,
    ) -> None:
        document = upload_file(
            simple_digital_pdf_file,
            paperless_dirs,
            source=source,
            capture=django_capture_on_commit_callbacks,
        )
        item = OutboxItem.objects.get(document=document)
        # No storage path and no default: it just stays with paperless
        assert item.status == Status.WAITING
        assert item.error == ""

    def test_index_only_documents_are_not_registered(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
        drive: SourceDrive,
        django_capture_on_commit_callbacks,
    ) -> None:
        copy = paperless_dirs.scratch_dir / "borrowed" / "a.pdf"
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(simple_digital_pdf_file, copy)
        with django_capture_on_commit_callbacks(execute=True):
            documents_tasks.consume_file(
                ConsumableDocument(
                    source=DocumentSource.ConsumeFolder,
                    original_file=copy,
                    source_location=LocationSpec(
                        drive_id=drive.pk,
                        path="/a.pdf",
                        external_id="x",
                    ).as_dict(),
                ),
                None,
            )
        assert Document.objects.count() == 1
        assert not OutboxItem.objects.exists()

    def test_versions_are_not_registered(self, drive: SourceDrive) -> None:
        root = DocumentFactory(filename="a.pdf")
        version = DocumentFactory(filename="b.pdf", root_document=root)
        assert outbox.register_upload(version) is None
        assert outbox.register_upload(root) is not None


# --------------------------------------------------------------------------
# REST API
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("upload_settings")
class TestApi:
    @pytest.fixture
    def client(self, admin_user) -> APIClient:
        client = APIClient()
        client.force_authenticate(admin_user)
        return client

    def test_document_without_outbox(self, client: APIClient) -> None:
        document = DocumentFactory()
        response = client.get(f"/api/sources/documents/{document.pk}/")
        assert response.status_code == 200
        assert response.data["upload"] is None

    def test_preview_and_retry(
        self,
        client: APIClient,
        drive: SourceDrive,
        invoices: StoragePath,
        upload_settings: SettingsWrapper,
        django_capture_on_commit_callbacks,
        mocker,
    ) -> None:
        delay = mocker.patch.object(sources_tasks.upload_document, "delay")
        document = DocumentFactory(
            title="bill",
            filename="0000001.pdf",
            mime_type="application/pdf",
            storage_path=invoices,
            created=datetime.date(2026, 1, 1),
        )
        OutboxItem.objects.create(document=document)
        data = client.get(f"/api/sources/documents/{document.pk}/").data["upload"]
        assert data["status"] == "waiting"
        assert data["target"] == "/business/Invoices/none/2026/bill.pdf"
        assert data["drive"] == drive.pk
        assert data["drive_name"] == "Business"
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(f"/api/sources/documents/{document.pk}/upload/")
        assert response.status_code == 200, response.data
        assert response.data["status"] == "queued"
        delay.assert_called_once()

    def test_preview_shows_target_errors(
        self,
        client: APIClient,
        drive: SourceDrive,
    ) -> None:
        SourceDrive.objects.update(mode=SourceDrive.Mode.READ_ONLY)
        document = DocumentFactory(
            filename="0000001.pdf",
            storage_path=storage_path("{{ title }}", drive),
        )
        OutboxItem.objects.create(document=document)
        data = client.get(f"/api/sources/documents/{document.pk}/").data["upload"]
        assert data["target"] is None
        assert "read only" in data["error"]

    def test_document_that_stays_shows_no_upload(
        self,
        client: APIClient,
        drive: SourceDrive,
    ) -> None:
        document = DocumentFactory(filename="0000001.pdf")
        OutboxItem.objects.create(document=document)
        url = f"/api/sources/documents/{document.pk}/"
        assert client.get(url).data["upload"] is None
        assert client.post(f"{url}upload/").data["code"] == "not_in_outbox"

    def test_done_item_shows_uploaded_path(
        self,
        client: APIClient,
        drive: SourceDrive,
    ) -> None:
        document = DocumentFactory(filename=None)
        OutboxItem.objects.create(
            document=document,
            status=Status.DONE,
            drive=drive,
            path="/Scans/a (1).pdf",
        )
        data = client.get(f"/api/sources/documents/{document.pk}/").data["upload"]
        assert data["target"] == "/business/Scans/a (1).pdf"

    def test_retry_errors(
        self,
        client: APIClient,
        upload_settings: SettingsWrapper,
    ) -> None:
        document = DocumentFactory()
        url = f"/api/sources/documents/{document.pk}/upload/"
        response = client.post(url)
        assert response.status_code == 409
        assert response.data["code"] == "not_in_outbox"
        upload_settings.SOURCES_ENABLED = False
        response = client.post(url)
        assert response.data["code"] == "disabled"
        assert client.post("/api/sources/documents/999999/upload/").status_code == 404

    def test_retry_needs_change_permission(
        self,
        django_user_model,
        drive: SourceDrive,
    ) -> None:
        from django.contrib.auth.models import Permission

        user = django_user_model.objects.create_user("viewer")
        user.user_permissions.add(Permission.objects.get(codename="view_document"))
        document = DocumentFactory(owner=user, filename="0000001.pdf")
        OutboxItem.objects.create(document=document)
        client = APIClient()
        client.force_authenticate(user)
        response = client.post(f"/api/sources/documents/{document.pk}/upload/")
        assert response.status_code == 403
        other = DocumentFactory(owner=django_user_model.objects.create_user("x"))
        response = client.post(f"/api/sources/documents/{other.pk}/upload/")
        assert response.status_code == 404
        nobody = django_user_model.objects.create_user("nobody")
        client.force_authenticate(nobody)
        response = client.post(f"/api/sources/documents/{document.pk}/upload/")
        assert response.status_code == 403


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
    def test_default_follows_mode_and_capabilities(
        self,
        mode: str,
        expected: bool,  # noqa: FBT001
    ) -> None:
        from sources.testing.dummy import DummyDrive
        from sources_local.adapter import LocalFolderAdapter

        drive = DummyDrive()
        assert DummyAdapter(drive).can_upload() is False  # no mode at all
        drive.mode = mode
        assert DummyAdapter(drive).can_upload() is expected
        local = object.__new__(LocalFolderAdapter)
        local.drive = drive
        assert local.can_upload() is False
