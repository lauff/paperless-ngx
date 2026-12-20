"""Models for accounts, drives, sync state, locations, rules and ignored items."""

from __future__ import annotations

import logging

import pytest
from django.db import IntegrityError
from django.db import connection
from django.db import transaction

from documents.models import Document
from paperless_testing.factories import DocumentFactory
from sources.crypto import CredentialsError
from sources.exceptions import UnknownAdapter
from sources.models import DocumentLocation
from sources.models import PathRule
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import SyncState
from sources.registry import registry
from sources.testing.dummy import DummyAdapter
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import IgnoredItemFactory
from sources.testing.factories import PathRuleFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

pytestmark = pytest.mark.django_db


class TestSourceAccount:
    def test_credentials_are_encrypted_at_rest(self) -> None:
        account = SourceAccountFactory()
        account.credentials = {"refresh_token": "super-secret-refresh"}
        account.save()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT encrypted_credentials FROM sources_sourceaccount WHERE id = %s",
                [account.pk],
            )
            raw = cursor.fetchone()[0]
        assert "super-secret-refresh" not in raw
        assert raw
        account.refresh_from_db()
        assert account.credentials == {"refresh_token": "super-secret-refresh"}
        assert account.has_credentials

    def test_clearing_credentials(self) -> None:
        account = SourceAccountFactory()
        account.credentials = {"a": "b"}
        account.credentials = None
        assert account.encrypted_credentials == ""
        assert account.credentials == {}
        assert not account.has_credentials

    def test_credentials_not_in_str_or_repr(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        account = SourceAccountFactory(name="Mine")
        account.credentials = {"refresh_token": "tok-xyz"}
        account.save()
        logging.getLogger("test").warning("account %s %r", account, account)
        assert "tok-xyz" not in caplog.text
        assert "tok-xyz" not in str(account)
        assert "tok-xyz" not in repr(account)
        assert account.encrypted_credentials not in repr(account)

    def test_changed_secret_raises_credentials_error(self, settings) -> None:
        account = SourceAccountFactory()
        account.credentials = {"a": "b"}
        account.save()
        settings.SOURCES_SECRET_KEY = "rotated"
        account.refresh_from_db()
        with pytest.raises(CredentialsError):
            _ = account.credentials

    def test_several_accounts_of_same_type(self) -> None:
        SourceAccountFactory(adapter_type="onedrive", name="Private")
        SourceAccountFactory(adapter_type="onedrive", name="Business")
        assert SourceAccount.objects.filter(adapter_type="onedrive").count() == 2

    def test_defaults(self) -> None:
        account = SourceAccountFactory()
        assert account.status == SourceAccount.Status.OK
        assert account.kind == SourceAccount.Kind.OTHER
        assert account.owner is None

    def test_owner_deletion_keeps_account(self, regular_user) -> None:
        account = SourceAccountFactory(owner=regular_user)
        regular_user.delete()
        account.refresh_from_db()
        assert account.owner is None


class TestSourceDrive:
    def test_short_name_unique(self) -> None:
        SourceDriveFactory(short_name="business")
        with pytest.raises(IntegrityError), transaction.atomic():
            SourceDriveFactory(short_name="business")

    def test_unique_per_account_and_root(self) -> None:
        drive = SourceDriveFactory(external_id="d1", root_path="/")
        SourceDriveFactory(account=drive.account, external_id="d1", root_path="/Sub")
        with pytest.raises(IntegrityError), transaction.atomic():
            SourceDriveFactory(account=drive.account, external_id="d1", root_path="/")

    def test_same_drive_in_two_accounts(self) -> None:
        SourceDriveFactory(external_id="shared")
        SourceDriveFactory(external_id="shared")
        assert SourceDrive.objects.filter(external_id="shared").count() == 2

    def test_account_deletion_cascades(self) -> None:
        drive = SourceDriveFactory()
        SyncState.objects.create(drive=drive)
        drive.account.delete()
        assert not SourceDrive.objects.exists()
        assert not SyncState.objects.exists()

    def test_get_adapter(self) -> None:
        drive = SourceDriveFactory(account__adapter_type="dummy")
        registry.register(DummyAdapter)
        try:
            adapter = drive.get_adapter()
        finally:
            registry.unregister("dummy")
        assert isinstance(adapter, DummyAdapter)
        assert adapter.drive is drive
        assert drive.adapter_type == "dummy"

    def test_get_adapter_unknown_type(self) -> None:
        drive = SourceDriveFactory(account__adapter_type="nope")
        with pytest.raises(UnknownAdapter):
            drive.get_adapter()

    def test_str(self) -> None:
        assert str(SourceDriveFactory(name="Biz", short_name="biz")) == "Biz [biz]"


class TestSyncState:
    def test_defaults(self) -> None:
        state = SyncState.objects.create(drive=SourceDriveFactory())
        assert state.cursor is None
        assert state.last_counts == {}
        assert state.warnings == []
        assert state.items_total == 0

    def test_one_per_drive(self) -> None:
        drive = SourceDriveFactory()
        SyncState.objects.create(drive=drive)
        with pytest.raises(IntegrityError), transaction.atomic():
            SyncState.objects.create(drive=drive)


class TestDocumentLocation:
    def test_several_locations_across_drives(self) -> None:
        doc = DocumentFactory(filename=None)
        a = DocumentLocationFactory(document=doc)
        b = DocumentLocationFactory(document=doc)
        assert a.drive != b.drive
        assert set(doc.source_locations.all()) == {a, b}

    def test_file_name_derived_from_path(self) -> None:
        loc = DocumentLocationFactory(path="/Finance/2024/Rechnung März.pdf")
        assert loc.file_name == "Rechnung März.pdf"

    def test_explicit_file_name_kept(self) -> None:
        loc = DocumentLocationFactory(path="/a/b.pdf", file_name="other.pdf")
        assert loc.file_name == "other.pdf"

    def test_unique_external_id_per_drive(self) -> None:
        loc = DocumentLocationFactory(external_id="x")
        DocumentLocationFactory(external_id="x")  # other drive: fine
        with pytest.raises(IntegrityError), transaction.atomic():
            DocumentLocationFactory(drive=loc.drive, external_id="x")

    def test_several_pending_uploads_without_external_id(self) -> None:
        drive = SourceDriveFactory()
        for _ in range(2):
            DocumentLocationFactory(
                drive=drive,
                external_id="",
                status=DocumentLocation.Status.PENDING_UPLOAD,
            )
        assert drive.locations.count() == 2

    def test_hard_delete_document_cascades_to_locations(self) -> None:
        loc = DocumentLocationFactory()
        loc.document.hard_delete()
        assert not DocumentLocation.objects.exists()

    def test_trash_soft_deletes_and_restore_brings_back_locations(self) -> None:
        loc = DocumentLocationFactory()
        doc = loc.document
        doc.delete()
        assert Document.deleted_objects.filter(pk=doc.pk).exists()
        assert not DocumentLocation.objects.filter(pk=loc.pk).exists()
        assert DocumentLocation.deleted_objects.filter(pk=loc.pk).exists()
        Document.deleted_objects.get(pk=doc.pk).restore(strict=False)
        assert DocumentLocation.objects.filter(pk=loc.pk).exists()

    def test_unique_constraint_covers_trashed_locations(self) -> None:
        loc = DocumentLocationFactory(external_id="kept")
        loc.document.delete()
        with pytest.raises(IntegrityError), transaction.atomic():
            DocumentLocationFactory(drive=loc.drive, external_id="kept")

    def test_drive_deletion_cascades_but_keeps_document(self) -> None:
        loc = DocumentLocationFactory()
        doc_pk = loc.document.pk
        loc.drive.delete()
        assert not DocumentLocation.objects.exists()
        assert Document.objects.filter(pk=doc_pk).exists()

    def test_as_item(self) -> None:
        loc = DocumentLocationFactory(
            external_id="ext",
            path="/a/b.pdf",
            etag="e",
            ctag="",
            size=5,
            sha256="ab" * 32,
            source_hash="qx",
        )
        item = loc.as_item()
        assert item.external_id == "ext"
        assert item.path == "/a/b.pdf"
        assert item.etag == "e"
        assert item.ctag is None
        assert item.size == 5
        assert item.sha256 == "ab" * 32
        assert item.source_hash == "qx"

    def test_str(self) -> None:
        loc = DocumentLocationFactory(drive__short_name="biz", path="/x.pdf")
        assert str(loc) == "biz:/x.pdf"

    def test_document_api_fields_unchanged(self, admin_client) -> None:
        loc = DocumentLocationFactory(document__title="External")
        response = admin_client.get(f"/api/documents/{loc.document.pk}/")
        assert response.status_code == 200
        plain = DocumentFactory(title="Plain")
        plain_response = admin_client.get(f"/api/documents/{plain.pk}/")
        assert set(response.json()) == set(plain_response.json())


class TestPathRuleAndIgnoredItem:
    def test_rules_ordered_by_position(self) -> None:
        drive = SourceDriveFactory()
        r2 = PathRuleFactory(drive=drive, position=2)
        r0 = PathRuleFactory(drive=drive, position=0)
        r1 = PathRuleFactory(drive=drive, position=1, kind=PathRule.Kind.EXCLUDE)
        assert list(drive.path_rules.all()) == [r0, r1, r2]
        assert str(r1) == "exclude: *.pdf"

    def test_ignored_unique_per_drive(self) -> None:
        item = IgnoredItemFactory(external_id="img")
        with pytest.raises(IntegrityError), transaction.atomic():
            IgnoredItemFactory(drive=item.drive, external_id="img")
        assert str(item).endswith(item.path)
