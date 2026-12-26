"""document_exporter / document_importer with external documents (#41)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from io import StringIO
from typing import TYPE_CHECKING
from typing import Any
from zipfile import ZipFile

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from documents.models import Document
from documents.models import SavedView
from documents.models import SavedViewFilterRule
from documents.settings import EXPORTER_ARCHIVE_NAME
from documents.settings import EXPORTER_FILE_NAME
from documents.settings import EXPORTER_THUMBNAIL_NAME
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import StoragePathFactory
from paperless_testing.factories import UserFactory
from sources import access
from sources import export as sources_export
from sources import ownership
from sources import splitting
from sources import storage_assignment
from sources.export import EXTERNAL_ORIGINAL
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PhotoCheckExemption
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import StoragePathAssignment
from sources.models import StoragePathRule
from sources.models import SyncState
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import IgnoredItemFactory
from sources.testing.factories import PathRuleFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory
from sources.testing.factories import SyncStateFactory

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings

pytestmark = [pytest.mark.django_db, pytest.mark.management]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(folder: Path) -> dict[str, tuple[bytes, int, float]]:
    """Content, size and mtime of every file below ``folder``."""
    return {
        str(path.relative_to(folder)): (
            path.read_bytes(),
            path.stat().st_size,
            path.stat().st_mtime,
        )
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def without_timestamps(row: dict[str, Any]) -> dict[str, Any]:
    """Django's serializer keeps milliseconds only; compare everything else."""
    return {key: value for key, value in row.items() if not hasattr(value, "tzinfo")}


def manifest_records(export_dir: Path) -> list[dict[str, Any]]:
    return json.loads((export_dir / "manifest.json").read_text())


def records_of(export_dir: Path, model: str) -> list[dict[str, Any]]:
    return [r for r in manifest_records(export_dir) if r["model"] == model]


def document_record(export_dir: Path, pk: int) -> dict[str, Any]:
    return next(
        r for r in records_of(export_dir, "documents.document") if r["pk"] == pk
    )


class Collection:
    """A mixed collection: upstream documents and files in a local folder."""

    def __init__(self, dirs, mount: Path, thumbnail: Path, pdf: Path) -> None:
        self.dirs = dirs
        self.mount = mount
        self.thumbnail = thumbnail
        self.pdf = pdf
        self.account = SourceAccount.objects.create(
            adapter_type="local",
            name="NAS",
        )
        self.drive = SourceDrive.objects.create(
            account=self.account,
            kind=SourceDrive.Kind.LOCAL,
            external_id=str(mount),
            name="NAS",
            short_name="nas",
        )

    def _with_thumbnail(self, doc: Document) -> Document:
        doc.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.thumbnail, doc.thumbnail_path)
        return doc

    def upstream(self, title: str = "Upstream") -> Document:
        content = self.pdf.read_bytes()
        doc = DocumentFactory(
            title=title,
            filename=None,
            mime_type="application/pdf",
            checksum=sha256(content),
        )
        Document.objects.filter(pk=doc.pk).update(filename=f"{doc.pk:07}.pdf")
        doc.refresh_from_db()
        doc.source_path.parent.mkdir(parents=True, exist_ok=True)
        doc.source_path.write_bytes(content)
        return self._with_thumbnail(doc)

    def external(
        self,
        path: str = "/Taxes/notice.pdf",
        content: bytes = b"%PDF-1.4 external notice",
        **kwargs: Any,
    ) -> tuple[Document, DocumentLocation]:
        file = self.mount / path.lstrip("/")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        doc = self._with_thumbnail(
            DocumentFactory(
                filename=None,
                mime_type="application/pdf",
                checksum=sha256(content),
                **kwargs,
            ),
        )
        location = DocumentLocationFactory(
            document=doc,
            drive=self.drive,
            external_id=f"id:{path}",
            path=path,
            size=len(content),
            sha256=sha256(content),
            etag="etag-1",
            source_hash="qxh",
        )
        return doc, location

    def add_archive(self, doc: Document) -> None:
        # update() instead of save(): no file-move signals in a test fixture
        Document.objects.filter(pk=doc.pk).update(
            archive_filename=f"{doc.pk:07}.pdf",
            archive_checksum=sha256(self.pdf.read_bytes()),
        )
        doc.refresh_from_db()
        doc.archive_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.pdf, doc.archive_path)


@pytest.fixture
def mount(tmp_path: Path) -> Path:
    folder = tmp_path / "mount"
    folder.mkdir()
    return folder


@pytest.fixture
def export_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "export"
    folder.mkdir()
    return folder


@pytest.fixture
def collection(
    paperless_dirs,
    settings: Settings,
    tmp_path: Path,
    mount: Path,
    thumbnail_webp_file: Path,
    simple_digital_pdf_file: Path,
) -> Collection:
    settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"
    settings.SOURCES_CACHE_MAX_MB = 0
    return Collection(
        paperless_dirs,
        mount,
        thumbnail_webp_file,
        simple_digital_pdf_file,
    )


def export(target: Path, *args: str) -> str:
    out = StringIO()
    call_command(
        "document_exporter",
        str(target),
        "--no-progress-bar",
        *args,
        stdout=out,
        skip_checks=True,
    )
    return out.getvalue()


def import_(source: Path, *args: str) -> str:
    out = StringIO()
    call_command(
        "document_importer",
        str(source),
        "--no-progress-bar",
        *args,
        stdout=out,
        skip_checks=True,
    )
    return out.getvalue()


def wipe(dirs) -> None:
    """Empty database tables and media, like a fresh installation."""
    Document.global_objects.all().hard_delete()
    SourceAccount.objects.all().delete()
    for folder in (dirs.originals_dir, dirs.archive_dir, dirs.thumbnail_dir):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)


# --------------------------------------------------------------------------
# Units
# --------------------------------------------------------------------------


class TestModelCoverage:
    def test_every_sources_model_is_exported_or_excluded_on_purpose(self) -> None:
        labels = {model._meta.label_lower for model in sources_export.source_models()}
        decided = sources_export.EXPORTED_MODELS | set(
            sources_export.NOT_EXPORTED_MODELS,
        )
        assert labels - decided == set(), (
            "New sources model: add it to sources.export.manifest_querysets() "
            "or NOT_EXPORTED_MODELS"
        )

    def test_querysets_cover_exported_models(self) -> None:
        labels = {
            qs.model._meta.label_lower
            for qs in sources_export.manifest_querysets().values()
        }
        assert labels == sources_export.EXPORTED_MODELS

    def test_section_names_do_not_clash_with_upstream(self) -> None:
        upstream = {"documents", "notes", "tags", "users", "custom_field_instances"}
        assert not upstream & set(sources_export.manifest_querysets())


class TestPrepareRecord:
    def test_account_with_credentials_needs_sign_in(self) -> None:
        record = {
            "model": "sources.sourceaccount",
            "fields": {
                "encrypted_credentials": "gAAAA-secret",
                "status": "ok",
                "status_message": "",
            },
        }
        sources_export.prepare_record(record)
        assert record["fields"]["encrypted_credentials"] == ""
        assert record["fields"]["status"] == SourceAccount.Status.REAUTH_REQUIRED
        assert record["fields"]["status_message"] == sources_export.REAUTH_MESSAGE

    def test_account_without_credentials_keeps_status(self) -> None:
        record = {
            "model": "sources.sourceaccount",
            "fields": {"encrypted_credentials": "", "status": "ok"},
        }
        sources_export.prepare_record(record)
        assert record["fields"] == {"encrypted_credentials": "", "status": "ok"}

    def test_sync_state_loses_cursor(self) -> None:
        record = {
            "model": "sources.syncstate",
            "fields": {"cursor": "delta-link", "items_total": 3},
        }
        sources_export.prepare_record(record)
        assert record["fields"] == {"cursor": None, "items_total": 3}

    def test_other_records_unchanged(self) -> None:
        record = {"model": "documents.tag", "fields": {"name": "x", "cursor": "y"}}
        sources_export.prepare_record(record)
        assert record == {
            "model": "documents.tag",
            "fields": {"name": "x", "cursor": "y"},
        }


class TestIsExternal:
    def test_upstream_document(self) -> None:
        assert not sources_export.is_external_document(
            DocumentFactory(filename="0000001.pdf"),
        )

    def test_without_filename_and_locations_is_upstream(self) -> None:
        # e.g. a very old upstream document; exported like upstream does
        assert not sources_export.is_external_document(DocumentFactory(filename=None))

    def test_indexed_document(self) -> None:
        loc = DocumentLocationFactory()
        assert sources_export.is_external_document(loc.document)

    def test_stored_original_with_locations_is_upstream(self) -> None:
        loc = DocumentLocationFactory(document__filename="0000001.pdf")
        assert not sources_export.is_external_document(loc.document)

    def test_version_of_indexed_document(self) -> None:
        loc = DocumentLocationFactory()
        version = DocumentFactory(
            filename=None,
            root_document=loc.document,
            version_index=1,
        )
        assert sources_export.is_external_document(version)

    def test_trashed_document(self) -> None:
        loc = DocumentLocationFactory()
        loc.document.delete()
        doc = Document.global_objects.get(pk=loc.document.pk)
        assert sources_export.is_external_document(doc)

    def test_unsaved_document(self) -> None:
        assert not sources_export.is_external_document(
            DocumentFactory.build(filename=None),
        )


class TestOriginalToImport:
    def test_upstream_record(self) -> None:
        assert (
            sources_export.original_to_import(
                {EXPORTER_FILE_NAME: "a.pdf"},
                store_external=False,
            )
            == "a.pdf"
        )

    @pytest.mark.parametrize("store", [False, True])
    def test_reference_only(self, *, store: bool) -> None:
        record = {EXTERNAL_ORIGINAL: False}
        assert sources_export.original_to_import(record, store_external=store) is None

    def test_included_original_ignored_by_default(self) -> None:
        record = {EXTERNAL_ORIGINAL: True, EXPORTER_FILE_NAME: "a.pdf"}
        assert sources_export.original_to_import(record, store_external=False) is None

    def test_included_original_stored_on_request(self) -> None:
        record = {EXTERNAL_ORIGINAL: True, EXPORTER_FILE_NAME: "a.pdf"}
        assert sources_export.original_to_import(record, store_external=True) == "a.pdf"


# --------------------------------------------------------------------------
# Exporter
# --------------------------------------------------------------------------


class TestExport:
    def test_references_only_by_default(
        self,
        collection: Collection,
        export_dir: Path,
        mount: Path,
    ) -> None:
        upstream = collection.upstream()
        doc, loc = collection.external()
        collection.add_archive(doc)
        before = snapshot(mount)

        out = export(export_dir)

        record = document_record(export_dir, doc.pk)
        assert record[EXTERNAL_ORIGINAL] is False
        assert EXPORTER_FILE_NAME not in record
        # archive and thumbnail are paperless' own files and exported as usual
        assert (export_dir / record[EXPORTER_THUMBNAIL_NAME]).is_file()
        assert (export_dir / record[EXPORTER_ARCHIVE_NAME]).is_file()
        original_name = record[EXPORTER_ARCHIVE_NAME].replace("-archive.pdf", ".pdf")
        assert not (export_dir / original_name).exists()

        up = document_record(export_dir, upstream.pk)
        assert EXTERNAL_ORIGINAL not in up
        assert (export_dir / up[EXPORTER_FILE_NAME]).read_bytes() == (
            upstream.source_path.read_bytes()
        )

        locations = records_of(export_dir, "sources.documentlocation")
        assert [(r["pk"], r["fields"]["document"]) for r in locations] == [
            (loc.pk, doc.pk),
        ]
        fields = locations[0]["fields"]
        assert fields["drive"] == collection.drive.pk
        assert fields["external_id"] == "id:/Taxes/notice.pdf"
        assert fields["path"] == "/Taxes/notice.pdf"
        assert fields["sha256"] == doc.checksum
        assert "exported as references" in out
        assert snapshot(mount) == before

    def test_sources_tables_in_manifest(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        collection.account.credentials = {"refresh_token": "very-secret"}
        collection.account.save()
        local = SourceDriveFactory(account__adapter_type="local")
        SyncStateFactory(drive=collection.drive, cursor="delta-cursor", items_total=7)
        PathRuleFactory(drive=collection.drive, expression="/Photos/**", kind="exclude")
        IgnoredItemFactory(drive=collection.drive, external_id="x", path="/a.jpg")
        PhotoCheckExemption.objects.create(drive=collection.drive, external_id="p1")

        export(export_dir, "--no-thumbnail")

        raw = (export_dir / "manifest.json").read_text()
        assert "very-secret" not in raw
        assert collection.account.encrypted_credentials not in raw
        accounts = {
            r["pk"]: r["fields"]
            for r in records_of(export_dir, "sources.sourceaccount")
        }
        assert accounts[collection.account.pk]["status"] == "reauth_required"
        assert accounts[collection.account.pk]["encrypted_credentials"] == ""
        assert accounts[local.account.pk]["status"] == "ok"
        assert {r["pk"] for r in records_of(export_dir, "sources.sourcedrive")} == {
            collection.drive.pk,
            local.pk,
        }
        states = records_of(export_dir, "sources.syncstate")
        assert states[0]["fields"]["cursor"] is None
        assert states[0]["fields"]["items_total"] == 7
        assert records_of(export_dir, "sources.pathrule")[0]["fields"][
            "expression"
        ] == ("/Photos/**")
        assert records_of(export_dir, "sources.ignoreditem")[0]["fields"]["path"] == (
            "/a.jpg"
        )
        exemptions = records_of(export_dir, "sources.photocheckexemption")
        assert exemptions[0]["fields"]["external_id"] == "p1"
        # the database is never changed by an export
        collection.account.refresh_from_db()
        assert collection.account.credentials == {"refresh_token": "very-secret"}
        assert SyncState.objects.get().cursor == "delta-cursor"

    def test_include_external_originals(
        self,
        collection: Collection,
        export_dir: Path,
        mount: Path,
    ) -> None:
        doc, _ = collection.external(content=b"%PDF-1.4 fetched")
        before = snapshot(mount)

        out = export(export_dir, "--include-external-originals")

        record = document_record(export_dir, doc.pk)
        assert record[EXTERNAL_ORIGINAL] is True
        assert (export_dir / record[EXPORTER_FILE_NAME]).read_bytes() == (
            b"%PDF-1.4 fetched"
        )
        assert "originals exported: 1" in out
        assert snapshot(mount) == before, "the source must never be changed"

    def test_include_into_zip(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external(content=b"%PDF-1.4 zipped")

        export(export_dir, "--zip", "--zip-name", "x", "--include-external-originals")

        with ZipFile(export_dir / "x.zip") as zf:
            manifest = json.loads(zf.read("manifest.json"))
            record = next(
                r
                for r in manifest
                if r["model"] == "documents.document" and r["pk"] == doc.pk
            )
            assert zf.read(record[EXPORTER_FILE_NAME]) == b"%PDF-1.4 zipped"

    def test_unreachable_source_exports_reference(
        self,
        collection: Collection,
        export_dir: Path,
        mount: Path,
    ) -> None:
        doc, _ = collection.external()
        shutil.rmtree(mount)

        out = export(export_dir, "--include-external-originals")

        record = document_record(export_dir, doc.pk)
        assert record[EXTERNAL_ORIGINAL] is False
        assert EXPORTER_FILE_NAME not in record
        assert f"documents {doc.pk}" in out

    def test_changed_source_file_is_not_exported_as_original(
        self,
        collection: Collection,
        export_dir: Path,
        mount: Path,
    ) -> None:
        doc, _ = collection.external(path="/a.pdf", content=b"old")
        (mount / "a.pdf").write_bytes(b"changed after the last sync")

        export(export_dir, "--include-external-originals", "--no-thumbnail")

        assert document_record(export_dir, doc.pk)[EXTERNAL_ORIGINAL] is False

    def test_falls_back_to_next_location(
        self,
        collection: Collection,
        export_dir: Path,
        mount: Path,
    ) -> None:
        doc, _ = collection.external(path="/gone.pdf", content=b"same")
        (mount / "gone.pdf").unlink()
        DocumentLocationFactory(
            document=doc,
            drive=collection.drive,
            external_id="second",
            path="/copy.pdf",
            sha256=doc.checksum,
        )
        (mount / "copy.pdf").write_bytes(b"same")

        export(export_dir, "--include-external-originals", "--no-thumbnail")

        record = document_record(export_dir, doc.pk)
        assert (export_dir / record[EXPORTER_FILE_NAME]).read_bytes() == b"same"

    def test_deleted_locations_are_not_read(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, loc = collection.external()
        loc.status = DocumentLocation.Status.DELETED
        loc.save()

        export(export_dir, "--include-external-originals", "--no-thumbnail")

        assert document_record(export_dir, doc.pk)[EXTERNAL_ORIGINAL] is False

    def test_versions(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        root, _ = collection.external(path="/v.pdf", content=b"version 2")
        # The root's checksum is the first content, the location now holds
        # version 2 (upstream versioning keeps the root as first version).
        root.checksum = sha256(b"version 1")
        root.save()
        version = collection._with_thumbnail(
            DocumentFactory(
                filename=None,
                root_document=root,
                version_index=1,
                mime_type="application/pdf",
                checksum=sha256(b"version 2"),
            ),
        )

        export(export_dir, "--include-external-originals")

        root_record = document_record(export_dir, root.pk)
        version_record = document_record(export_dir, version.pk)
        assert root_record[EXTERNAL_ORIGINAL] is False, "old content is gone"
        assert version_record[EXTERNAL_ORIGINAL] is True
        assert (export_dir / version_record[EXPORTER_FILE_NAME]).read_bytes() == (
            b"version 2"
        )

    def test_repeated_export_reuses_existing_file(
        self,
        collection: Collection,
        export_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc, _ = collection.external(content=b"%PDF-1.4 big file")
        export(export_dir, "--include-external-originals", "--no-thumbnail")
        exported = export_dir / document_record(export_dir, doc.pk)[EXPORTER_FILE_NAME]
        mtime = exported.stat().st_mtime

        def no_fetch(location):
            raise AssertionError("must not fetch again")

        monkeypatch.setattr(sources_export, "_fetch_location", no_fetch)
        for args in ([], ["--compare-checksums"], ["--delete"]):
            export(export_dir, "--include-external-originals", "--no-thumbnail", *args)
            assert exported.read_bytes() == b"%PDF-1.4 big file"
            assert exported.stat().st_mtime == mtime
            assert document_record(export_dir, doc.pk)[EXTERNAL_ORIGINAL] is True

    def test_stale_file_in_export_is_replaced(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external(content=b"right")
        export(export_dir, "--include-external-originals", "--no-thumbnail")
        exported = export_dir / document_record(export_dir, doc.pk)[EXPORTER_FILE_NAME]
        exported.write_bytes(b"wrong")

        export(export_dir, "--include-external-originals", "--no-thumbnail")

        assert exported.read_bytes() == b"right"

    def test_delete_removes_original_no_longer_included(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external()
        export(export_dir, "--include-external-originals", "--no-thumbnail")
        exported = export_dir / document_record(export_dir, doc.pk)[EXPORTER_FILE_NAME]
        assert exported.is_file()

        export(export_dir, "--delete", "--no-thumbnail")

        assert not exported.exists()

    def test_data_only_never_fetches(
        self,
        collection: Collection,
        export_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc, _ = collection.external()
        monkeypatch.setattr(
            sources_export,
            "_fetch_location",
            lambda location: pytest.fail("fetched"),
        )

        export(export_dir, "--data-only", "--include-external-originals")

        record = document_record(export_dir, doc.pk)
        assert record[EXTERNAL_ORIGINAL] is False
        assert EXPORTER_FILE_NAME not in record

    def test_split_manifest(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, loc = collection.external()

        export(export_dir, "--split-manifest", "--include-external-originals")

        per_document = list(export_dir.glob("**/*-manifest.json"))
        assert len(per_document) == 1
        record = json.loads(per_document[0].read_text())[0]
        assert record["pk"] == doc.pk
        assert record[EXTERNAL_ORIGINAL] is True
        assert [
            r["pk"] for r in records_of(export_dir, "sources.documentlocation")
        ] == [
            loc.pk,
        ]

    def test_filename_format_and_folder_prefix(
        self,
        collection: Collection,
        export_dir: Path,
        settings: Settings,
    ) -> None:
        settings.FILENAME_FORMAT = "{{ title }}"
        doc, _ = collection.external(title="Notice")

        export(
            export_dir,
            "--use-filename-format",
            "--use-folder-prefix",
            "--include-external-originals",
        )

        record = document_record(export_dir, doc.pk)
        assert record[EXPORTER_FILE_NAME] == "originals/Notice.pdf"
        assert (export_dir / "originals" / "Notice.pdf").is_file()

    def test_trashed_document_and_location(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, loc = collection.external()
        doc.delete()

        export(export_dir, "--no-thumbnail")

        assert document_record(export_dir, doc.pk)[EXTERNAL_ORIGINAL] is False
        location = records_of(export_dir, "sources.documentlocation")[0]
        assert location["pk"] == loc.pk
        assert location["fields"]["deleted_at"] is not None


# --------------------------------------------------------------------------
# Round trip
# --------------------------------------------------------------------------


class TestRoundTrip:
    def test_mixed_collection(
        self,
        collection: Collection,
        export_dir: Path,
        mount: Path,
    ) -> None:
        collection.account.credentials = {"refresh_token": "secret"}
        collection.account.save()
        upstream = collection.upstream("Paper")
        doc, loc = collection.external(title="Notice")
        collection.add_archive(doc)
        dup = DocumentLocationFactory(
            document=doc,
            drive=SourceDriveFactory(account__adapter_type="local", short_name="usb"),
            external_id="usb-1",
            path="/Backup/notice.pdf",
            sha256=doc.checksum,
        )
        trashed, trashed_loc = collection.external(path="/old.pdf", content=b"old")
        trashed.delete()
        SyncStateFactory(drive=collection.drive, cursor="c", items_total=2)
        PathRuleFactory(drive=collection.drive, expression="*.pdf")
        IgnoredItemFactory(drive=collection.drive, external_id="i1", path="/x.jpg")
        PhotoCheckExemption.objects.create(drive=collection.drive, external_id="p1")
        expected_locations = {
            row["id"]: without_timestamps(row)
            for row in DocumentLocation.global_objects.values()
        }
        expected_doc = without_timestamps(Document.objects.values().get(pk=doc.pk))
        source_before = snapshot(mount)

        export(export_dir)
        wipe(collection.dirs)
        assert not DocumentLocation.global_objects.exists()

        out = import_(export_dir)

        assert snapshot(mount) == source_before
        assert "Sign in again to these source accounts to resume syncing: NAS" in out

        restored = Document.objects.values().get(pk=doc.pk)
        assert without_timestamps(restored) == expected_doc
        assert restored["filename"] is None
        imported_doc = Document.objects.get(pk=doc.pk)
        assert imported_doc.thumbnail_path.is_file()
        assert imported_doc.archive_path.is_file()
        assert not imported_doc.source_path.exists()
        assert not any(collection.dirs.originals_dir.glob(f"*{doc.pk}*"))
        assert access.is_external(imported_doc)

        # every reference survives, including the trashed document's
        assert {
            row["id"]: without_timestamps(row)
            for row in DocumentLocation.global_objects.values()
        } == expected_locations
        assert Document.deleted_objects.filter(pk=trashed.pk).exists()
        assert DocumentLocation.deleted_objects.filter(pk=trashed_loc.pk).exists()
        assert set(DocumentLocation.objects.values_list("pk", flat=True)) == {
            loc.pk,
            dup.pk,
        }

        account = SourceAccount.objects.get(pk=collection.account.pk)
        assert account.status == SourceAccount.Status.REAUTH_REQUIRED
        assert not account.has_credentials
        assert SourceDrive.objects.get(short_name="usb").account.status == "ok"
        assert SyncState.objects.get().cursor is None
        assert PathRule.objects.get().expression == "*.pdf"
        assert IgnoredItem.objects.get().path == "/x.jpg"
        exemption = PhotoCheckExemption.objects.get()
        assert (exemption.drive_id, exemption.external_id) == (
            collection.drive.pk,
            "p1",
        )

        # the upstream document is restored as before
        paper = Document.objects.get(pk=upstream.pk)
        assert paper.source_path.read_bytes() == (collection.pdf.read_bytes())

        # and the original is read from the source again
        with access.original_file(imported_doc) as path:
            assert path.read_bytes() == b"%PDF-1.4 external notice"

    def test_export_from_before_every_file_had_its_document(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        """Shared documents are split after the import (#188)."""
        doc, first = collection.external(title="Notice")
        second = DocumentLocationFactory(
            document=doc,
            drive=collection.drive,
            path="/Backup/notice.pdf",
            sha256=doc.checksum,
        )
        view = SavedView.objects.create(name="Both")
        SavedViewFilterRule.objects.create(saved_view=view, rule_type=1000, value="1")
        export(export_dir)
        wipe(collection.dirs)
        import_(export_dir)

        assert SavedViewFilterRule.objects.get().rule_type == 1001
        assert splitting.in_the_way()
        assert splitting.run() == splitting.DONE
        documents = dict(DocumentLocation.objects.values_list("pk", "document_id"))
        assert documents[first.pk] == doc.pk
        copy = Document.objects.exclude(pk=doc.pk).get()
        assert documents[second.pk] == copy.pk
        assert (copy.title, copy.checksum) == ("Notice", doc.checksum)
        assert copy.thumbnail_path.is_file()

    def test_import_ignores_included_originals_by_default(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external()
        export(export_dir, "--include-external-originals")
        wipe(collection.dirs)

        import_(export_dir)

        imported = Document.objects.get(pk=doc.pk)
        assert imported.filename is None
        assert not any(collection.dirs.originals_dir.rglob("*.pdf"))
        assert access.is_external(imported)

    def test_store_external_originals(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, loc = collection.external(content=b"%PDF-1.4 keep me")
        version_less, _ = collection.external(path="/gone.pdf", content=b"gone")
        (collection.mount / "gone.pdf").unlink()
        export(export_dir, "--include-external-originals")
        wipe(collection.dirs)

        import_(export_dir, "--store-external-originals")

        imported = Document.objects.get(pk=doc.pk)
        assert imported.filename == f"{doc.pk:07}.pdf"
        assert imported.source_path.read_bytes() == b"%PDF-1.4 keep me"
        assert not access.is_external(imported)
        assert DocumentLocation.objects.filter(pk=loc.pk).exists()
        # a document whose original could not be exported stays indexed
        assert Document.objects.get(pk=version_less.pk).filename is None

    def test_owner_and_permissions_round_trip(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        owner, reader = UserFactory(), UserFactory()
        collection.external()
        no_grants = {"users": [], "groups": []}
        ownership.save_permissions(
            collection.account,
            owner_id=owner.pk,
            grants={"view": {"users": [reader.pk]}, "change": no_grants},
        )
        ownership.save_permissions(
            collection.drive,
            owner_id=reader.pk,
            grants={"view": no_grants, "change": {"users": [owner.pk]}},
        )
        unconfirmed = SourceAccountFactory(
            name="Old",
            owner=owner,
            permissions_confirmed=False,
        )
        sources = [collection.account, collection.drive, unconfirmed]
        before = [ownership.stored_permissions(source) for source in sources]
        export(export_dir)
        wipe(collection.dirs)

        import_(export_dir)

        for source in sources:
            source.refresh_from_db()
        assert [ownership.stored_permissions(s) for s in sources] == before
        assert [ownership.is_confirmed(s) for s in sources] == [True, True, False]
        assert collection.drive.inherit_permissions is False

    @pytest.mark.parametrize("old_export", [False, True])
    def test_storage_path_rules_round_trip(
        self,
        collection: Collection,
        export_dir: Path,
        *,
        old_export: bool,
    ) -> None:
        """#214. An export from before gets what the update would have given it."""
        path = StoragePathFactory(match="tax", matching_algorithm=1)
        document, _ = collection.external()
        Document.objects.filter(pk=document.pk).update(storage_path=path)
        storage_assignment.fix(Document.objects.get(pk=document.pk))
        rules = list(StoragePathRule.objects.values())
        states = list(StoragePathAssignment.objects.values())
        assert rules[0]["enabled"]
        assert len(states) == 1
        if old_export:
            StoragePathRule.objects.all().delete()
            StoragePathAssignment.objects.all().delete()
        export(export_dir)
        wipe(collection.dirs)
        path.delete()

        import_(export_dir)

        found_rules = list(StoragePathRule.objects.values())
        found_states = list(StoragePathAssignment.objects.values())
        if old_export:
            for row in (*rules, *found_rules, *states, *found_states):
                row.pop("id")
        assert found_rules == rules
        assert found_states == states

    def test_zip_round_trip(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, loc = collection.external()
        export(export_dir, "--zip", "--zip-name", "backup")
        wipe(collection.dirs)

        import_(export_dir / "backup.zip")

        assert Document.objects.get(pk=doc.pk).filename is None
        assert DocumentLocation.objects.get().pk == loc.pk

    def test_split_manifest_round_trip(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external()
        upstream = collection.upstream()
        export(export_dir, "--split-manifest")
        wipe(collection.dirs)

        import_(export_dir)

        assert Document.objects.get(pk=doc.pk).filename is None

        assert Document.objects.get(pk=upstream.pk).source_path.is_file()
        assert DocumentLocation.objects.get().document_id == doc.pk

    def test_data_only_round_trip(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external()
        export(export_dir, "--data-only")
        wipe(collection.dirs)

        import_(export_dir, "--data-only")

        assert DocumentLocation.objects.get().document_id == doc.pk


class TestImportValidation:
    def test_external_record_without_file_is_valid(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        collection.external()
        export(export_dir)
        wipe(collection.dirs)
        import_(export_dir)  # no CommandError

    def test_missing_included_original_is_reported(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external()
        export(export_dir, "--include-external-originals", "--no-thumbnail")
        (export_dir / document_record(export_dir, doc.pk)[EXPORTER_FILE_NAME]).unlink()
        wipe(collection.dirs)

        with pytest.raises(CommandError, match="does not appear to be in the source"):
            import_(export_dir)

    def test_record_without_file_and_marker_still_fails(
        self,
        paperless_dirs,
        export_dir: Path,
    ) -> None:
        (export_dir / "manifest.json").write_text(
            json.dumps([{"model": "documents.document", "pk": 1, "fields": {}}]),
        )
        with pytest.raises(CommandError, match="does not refer to an actual document"):
            import_(export_dir)

    def test_missing_archive_of_external_document_is_reported(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        doc, _ = collection.external()
        collection.add_archive(doc)
        export(export_dir, "--no-thumbnail")
        (
            export_dir / document_record(export_dir, doc.pk)[EXPORTER_ARCHIVE_NAME]
        ).unlink()
        wipe(collection.dirs)

        with pytest.raises(CommandError, match="does not appear to be in the source"):
            import_(export_dir)


def test_export_never_opens_source_files_for_writing(
    collection: Collection,
    export_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard: no write, rename or delete reaches the mount during export."""
    collection.external()
    mount = str(collection.mount)
    real_open = os.open

    def guarded_open(path, flags, *args, **kwargs):
        if str(path).startswith(mount) and flags & (
            os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
        ):
            raise AssertionError(f"write access to {path}")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded_open)
    for name in ("unlink", "rename", "replace", "remove", "utime", "chmod"):
        real = getattr(os, name)

        def guarded(path, *args, _real=real, _name=name, **kwargs):
            if str(path).startswith(mount):
                raise AssertionError(f"{_name} on {path}")
            return _real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, guarded)

    export(export_dir, "--include-external-originals")
    export(export_dir, "--include-external-originals", "--zip")

    def test_deleted_file_can_still_be_restored(
        self,
        collection: Collection,
        export_dir: Path,
    ) -> None:
        document, location = collection.external(path="/a.pdf", content=b"a")
        document.delete()
        row = DeletedFile.objects.create(
            document_id=document.pk,
            drive=location.drive,
            path="/a.pdf",
            place=DeletedFile.Place.TRASH_FOLDER,
            status=DeletedFile.Status.DONE,
            removed={"place": "trash_folder", "path": "/.paperless-trash/a.pdf"},
        )
        export(export_dir)
        wipe(collection.dirs)

        import_(export_dir)

        restored = DeletedFile.objects.get()
        assert restored.document_id == document.pk
        assert restored.removed == row.removed
        assert restored.place == "trash_folder"
