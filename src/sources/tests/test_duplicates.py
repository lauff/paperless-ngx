"""Duplicates: identical files are one document with several locations (#39)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from documents import tasks
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.models import Correspondent
from documents.models import Document
from documents.models import Tag
from sources.consumer import IndexOnlyError
from sources.consumer import LocationSpec
from sources.duplicates import discard_borrowed_copy
from sources.duplicates import find_duplicate
from sources.duplicates import multi_location_count
from sources.duplicates import store_location
from sources.hashing import hash_file
from sources.models import DocumentLocation
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from paperless_testing.dirs import PaperlessDirs

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
SIMPLE_PNG = SAMPLES / "simple.png"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def new_document(checksum: str = "c" * 64, **kwargs) -> Document:
    return Document.objects.create(
        title=kwargs.pop("title", "doc"),
        checksum=checksum,
        mime_type="application/pdf",
        **kwargs,
    )


@pytest.fixture
def drives(db: None):
    return SourceDriveFactory(short_name="private"), SourceDriveFactory(
        short_name="business",
    )


@pytest.fixture
def source_root(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    return root


def borrow(original: Path, scratch: Path, name: str | None = None) -> Path:
    target = scratch / "borrowed" / (name or original.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(original, target)
    return target


def consume(original_file: Path, spec: LocationSpec | None, overrides=None):
    return tasks.consume_file(
        ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=original_file,
            source_location=spec.as_dict() if spec else None,
        ),
        overrides,
    )


class TestFindDuplicate:
    def test_no_hash_no_match(self, drives) -> None:
        DocumentLocationFactory(document=new_document(), drive=drives[0], size=1)
        assert find_duplicate(size=1) is None

    def test_by_sha256_of_a_location(self, drives) -> None:
        document = new_document(checksum="x" * 64)
        DocumentLocationFactory(
            document=document,
            drive=drives[0],
            sha256="s" * 64,
            size=5,
        )
        assert find_duplicate(size=5, sha256="s" * 64) == document
        assert find_duplicate(size=5, sha256="t" * 64) is None

    def test_by_source_hash_needs_matching_size(self, drives) -> None:
        document = new_document()
        DocumentLocationFactory(
            document=document,
            drive=drives[0],
            source_hash="QXH=",
            size=10,
        )
        assert find_duplicate(size=10, source_hash="QXH=") == document
        assert find_duplicate(size=11, source_hash="QXH=") is None
        assert find_duplicate(size=None, source_hash="QXH=") is None

    def test_by_checksum_of_a_document_without_locations(self, db: None) -> None:
        uploaded = new_document(checksum="u" * 64)
        assert find_duplicate(size=3, sha256="u" * 64) == uploaded

    def test_by_archive_checksum(self, db: None) -> None:
        document = new_document(checksum="a" * 64, archive_checksum="b" * 64)
        assert find_duplicate(size=3, sha256="b" * 64) == document

    def test_prefers_active_over_trashed(self, drives) -> None:
        trashed = new_document(title="trashed")
        active = new_document(title="active")
        DocumentLocationFactory(document=trashed, drive=drives[0], sha256="s" * 64)
        DocumentLocationFactory(document=active, drive=drives[1], sha256="s" * 64)
        trashed.delete()
        assert find_duplicate(size=None, sha256="s" * 64) == active

    def test_finds_trashed_document(self, drives) -> None:
        document = new_document()
        DocumentLocationFactory(document=document, drive=drives[0], sha256="s" * 64)
        document.delete()
        found = find_duplicate(size=None, sha256="s" * 64)
        assert found is not None
        assert found.pk == document.pk
        assert found.deleted_at is not None

    def test_version_resolves_to_root(self, db: None) -> None:
        root = new_document(checksum="r" * 64)
        new_document(checksum="v" * 64, root_document=root)
        assert find_duplicate(size=None, sha256="v" * 64) == root


class TestStoreLocation:
    def test_creates_location(self, drives) -> None:
        document = new_document()
        spec = LocationSpec(
            drive_id=drives[0].pk,
            path="/a/b.pdf",
            external_id="E",
            size=4,
        )
        location = store_location(document, spec, sha256="s" * 64)
        assert location.document == document
        assert location.file_name == "b.pdf"
        assert location.sha256 == "s" * 64
        assert location.status == DocumentLocation.Status.PRESENT

    def test_reuses_row_of_same_item_and_restores_it(self, drives) -> None:
        old = new_document(title="old")
        new = new_document(title="new")
        row = DocumentLocationFactory(
            document=old,
            drive=drives[0],
            external_id="E",
            path="/old.pdf",
        )
        row.delete()
        spec = LocationSpec(drive_id=drives[0].pk, path="/new.pdf", external_id="E")
        location = store_location(new, spec)
        assert location.pk == row.pk
        assert location.document == new
        assert location.path == "/new.pdf"
        assert location.file_name == "new.pdf"
        assert DocumentLocation.objects.filter(pk=row.pk).exists()

    def test_moves_location_by_id(self, drives) -> None:
        old = new_document(title="old")
        new = new_document(title="new")
        row = DocumentLocationFactory(
            document=old,
            drive=drives[0],
            external_id="",
            path="/x.pdf",
        )
        spec = LocationSpec(drive_id=drives[0].pk, path="/x.pdf", location_id=row.pk)
        assert store_location(new, spec).pk == row.pk
        row.refresh_from_db()
        assert row.document == new

    def test_restores_trashed_document(self, drives) -> None:
        document = new_document()
        document.delete()
        spec = LocationSpec(drive_id=drives[0].pk, path="/x.pdf", external_id="E")
        store_location(Document.global_objects.get(pk=document.pk), spec)
        document.refresh_from_db()
        assert document.deleted_at is None
        assert Document.objects.filter(pk=document.pk).exists()

    def test_attaches_to_root_of_a_version(self, drives) -> None:
        root = new_document(checksum="r" * 64)
        version = new_document(checksum="v" * 64, root_document=root)
        spec = LocationSpec(drive_id=drives[0].pk, path="/x.pdf")
        assert store_location(version, spec).document == root


class TestMultiLocationCount:
    def test_counts_present_locations_only(self, drives) -> None:
        one = new_document()
        two = new_document()
        three = new_document()
        DocumentLocationFactory(document=one, drive=drives[0])
        DocumentLocationFactory(document=two, drive=drives[0])
        DocumentLocationFactory(document=two, drive=drives[1])
        DocumentLocationFactory(document=three, drive=drives[0])
        DocumentLocationFactory(
            document=three,
            drive=drives[1],
            status=DocumentLocation.Status.DELETED,
        )
        assert multi_location_count() == 1


class TestDiscardBorrowedCopy:
    def test_deletes_copy(self, paperless_dirs: PaperlessDirs) -> None:
        copy = paperless_dirs.scratch_dir / "x.pdf"
        copy.write_bytes(b"x")
        discard_borrowed_copy(copy)
        assert not copy.exists()

    def test_refuses_original(
        self,
        paperless_dirs: PaperlessDirs,
        source_root: Path,
    ) -> None:
        original = source_root / "x.pdf"
        original.write_bytes(b"x")
        with pytest.raises(IndexOnlyError):
            discard_borrowed_copy(original)
        assert original.is_file()


@pytest.mark.django_db
@pytest.mark.usefixtures("fake_progress_manager")
class TestDuplicateConsumption:
    def test_two_drives_one_document_ocr_once(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
        mocker,
    ) -> None:
        private = source_root / "private.pdf"
        business = source_root / "business.pdf"
        shutil.copy2(simple_digital_pdf_file, private)
        shutil.copy2(simple_digital_pdf_file, business)
        spy = mocker.spy(tasks, "ConsumerPlugin")

        consume(
            borrow(private, paperless_dirs.scratch_dir),
            LocationSpec(
                drive_id=drives[0].pk,
                path="/Taxes/private.pdf",
                external_id="P1",
            ),
        )
        borrowed = borrow(business, paperless_dirs.scratch_dir)
        result = consume(
            borrowed,
            LocationSpec(
                drive_id=drives[1].pk,
                path="/Finance/business.pdf",
                external_id="B1",
            ),
        )

        document = Document.objects.get()
        assert "reason" in result
        # The parser/consumer ran for the first file only.
        assert spy.call_count == 1
        assert len(list(paperless_dirs.thumbnail_dir.iterdir())) == 1
        locations = document.source_locations.order_by("drive__short_name")
        assert [(loc.drive.short_name, loc.path) for loc in locations] == [
            ("business", "/Finance/business.pdf"),
            ("private", "/Taxes/private.pdf"),
        ]
        assert {loc.sha256 for loc in locations} == {document.checksum}
        assert not borrowed.exists()
        assert private.is_file()
        assert business.is_file()
        assert multi_location_count() == 1

    def test_match_by_source_hash_without_download(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        # The local adapter reports quickXorHash too, so a local copy and a
        # OneDrive copy (Graph reports quickXorHash) group before any download.
        local = source_root / "local.pdf"
        shutil.copy2(simple_digital_pdf_file, local)
        _, qxh, size = hash_file(local)
        consume(
            borrow(local, paperless_dirs.scratch_dir),
            LocationSpec(
                drive_id=drives[0].pk,
                path="/local.pdf",
                size=size,
                source_hash=qxh,
            ),
        )
        document = Document.objects.get()
        # What the sync does for a OneDrive item before downloading it:
        assert find_duplicate(size=size, source_hash=qxh) == document
        store_location(
            document,
            LocationSpec(
                drive_id=drives[1].pk,
                path="/remote.pdf",
                external_id="R",
                size=size,
                source_hash=qxh,
            ),
        )
        assert document.source_locations.count() == 2

    def test_tags_are_shared_by_all_copies(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        for drive, name in zip(drives, ("a.pdf", "b.pdf"), strict=True):
            original = source_root / name
            shutil.copy2(simple_digital_pdf_file, original)
            consume(
                borrow(original, paperless_dirs.scratch_dir),
                LocationSpec(drive_id=drive.pk, path=f"/{name}", external_id=name),
            )
        document = Document.objects.get()
        tag = Tag.objects.create(name="Taxes")
        document.tags.add(tag)
        for location in DocumentLocation.objects.all():
            assert list(location.document.tags.all()) == [tag]

    def test_reappearing_copy_restores_trashed_document(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        original = source_root / "a.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        consume(
            borrow(original, paperless_dirs.scratch_dir),
            LocationSpec(drive_id=drives[0].pk, path="/a.pdf", external_id="A"),
        )
        document = Document.objects.get()
        document.tags.add(Tag.objects.create(name="kept"))
        document.delete()
        assert not Document.objects.exists()

        consume(
            borrow(original, paperless_dirs.scratch_dir, "again.pdf"),
            LocationSpec(drive_id=drives[1].pk, path="/again.pdf", external_id="B"),
        )
        restored = Document.objects.get()
        assert restored.pk == document.pk
        assert [t.name for t in restored.tags.all()] == ["kept"]
        assert restored.source_locations.filter(path="/again.pdf").exists()

    def test_modified_copy_splits_off_with_copied_metadata(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        a = source_root / "a.pdf"
        b = source_root / "b.pdf"
        shutil.copy2(simple_digital_pdf_file, a)
        shutil.copy2(simple_digital_pdf_file, b)
        consume(
            borrow(a, paperless_dirs.scratch_dir),
            LocationSpec(drive_id=drives[0].pk, path="/a.pdf", external_id="A"),
        )
        consume(
            borrow(b, paperless_dirs.scratch_dir),
            LocationSpec(drive_id=drives[1].pk, path="/b.pdf", external_id="B"),
        )
        old = Document.objects.get()
        old.correspondent = Correspondent.objects.create(name="Tax office")
        old.title = "Tax notice"
        old.save()
        old.tags.add(Tag.objects.create(name="Taxes"))
        moved = old.source_locations.get(external_id="B")

        # b.pdf was edited: the event handling consumes the new content with
        # the existing location and the old document's metadata.
        shutil.copy2(SIMPLE_PNG, b)
        consume(
            borrow(b, paperless_dirs.scratch_dir, "b.png"),
            LocationSpec(
                drive_id=drives[1].pk,
                path="/b.pdf",
                external_id="B",
                location_id=moved.pk,
            ),
            DocumentMetadataOverrides.from_document(old),
        )

        new = Document.objects.exclude(pk=old.pk).get()
        assert new.title == "Tax notice"
        assert new.correspondent == old.correspondent
        assert [t.name for t in new.tags.all()] == ["Taxes"]
        moved.refresh_from_db()
        assert moved.document == new
        assert moved.sha256 == new.checksum
        assert list(old.source_locations.values_list("external_id", flat=True)) == ["A"]
        assert DocumentLocation.objects.count() == 2

    def test_modified_copy_joins_matching_document(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        pdf = source_root / "a.pdf"
        png = source_root / "scan.png"
        shutil.copy2(simple_digital_pdf_file, pdf)
        shutil.copy2(SIMPLE_PNG, png)
        consume(
            borrow(pdf, paperless_dirs.scratch_dir),
            LocationSpec(drive_id=drives[0].pk, path="/a.pdf", external_id="A"),
        )
        consume(
            borrow(pdf, paperless_dirs.scratch_dir, "b.pdf"),
            LocationSpec(drive_id=drives[1].pk, path="/b.pdf", external_id="B"),
        )
        consume(
            borrow(png, paperless_dirs.scratch_dir),
            LocationSpec(drive_id=drives[0].pk, path="/scan.png", external_id="S"),
        )
        pdf_doc = Document.objects.get(source_locations__external_id="A")
        png_doc = Document.objects.get(source_locations__external_id="S")
        moved = DocumentLocation.objects.get(external_id="B")

        # b.pdf now has the same content as scan.png
        consume(
            borrow(png, paperless_dirs.scratch_dir, "b-new.png"),
            LocationSpec(
                drive_id=drives[1].pk,
                path="/b.pdf",
                external_id="B",
                location_id=moved.pk,
            ),
            DocumentMetadataOverrides.from_document(pdf_doc),
        )
        assert Document.objects.count() == 2
        moved.refresh_from_db()
        assert moved.document == png_doc
        assert list(pdf_doc.source_locations.values_list("external_id", flat=True)) == [
            "A",
        ]

    def test_uploads_keep_upstream_duplicate_handling(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        settings: Settings,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        settings.CONSUMER_DELETE_DUPLICATES = True
        original = source_root / "a.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        consume(
            borrow(original, paperless_dirs.scratch_dir),
            LocationSpec(drive_id=drives[0].pk, path="/a.pdf"),
        )
        result = consume(
            borrow(original, paperless_dirs.scratch_dir, "upload.pdf"),
            None,
        )
        assert result["duplicate_of"] == Document.objects.get().pk
        assert DocumentLocation.objects.count() == 1

    def test_same_item_consumed_twice_is_idempotent(
        self,
        paperless_dirs: PaperlessDirs,
        drives,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        original = source_root / "a.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        spec = LocationSpec(drive_id=drives[0].pk, path="/a.pdf", external_id="A")
        consume(borrow(original, paperless_dirs.scratch_dir), spec)
        consume(borrow(original, paperless_dirs.scratch_dir), spec)
        assert Document.objects.count() == 1
        assert DocumentLocation.objects.count() == 1
        assert sha256(original) == Document.objects.get().checksum
