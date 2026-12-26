"""Index-only consumption: the consumer only borrows a temporary copy (#38)."""

from __future__ import annotations

import datetime
import hashlib
import pickle
import shutil
import stat
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from documents import tasks
from documents.barcodes import BarcodePlugin
from documents.consumer import ConsumerError
from documents.consumer import ConsumerPlugin
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.double_sided import CollatePlugin
from documents.models import Document
from paperless.parsers.tesseract import RasterisedDocumentParser
from sources.consumer import IndexOnlyError
from sources.consumer import LocationSpec
from sources.consumer import attach_location
from sources.consumer import borrow_roots
from sources.consumer import check_borrowed_copy
from sources.consumer import index_only_plugins
from sources.consumer import is_index_only
from sources.consumer import refine_mime_type
from sources.models import DocumentLocation
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from paperless_testing.dirs import PaperlessDirs

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
SIMPLE_PNG = SAMPLES / "simple.png"
PATCH_T_MIDDLE = SAMPLES / "barcodes" / "patch-code-t-middle.pdf"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def files_below(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


@pytest.fixture
def source_root(tmp_path: Path) -> Path:
    """A read-only 'source' folder holding the originals."""
    root = tmp_path / "source"
    (root / "Taxes").mkdir(parents=True)
    return root


def make_readonly(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        mode = path.stat().st_mode
        path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


@pytest.fixture
def drive(db: None):
    return SourceDriveFactory(short_name="docs")


def borrow(original: Path, scratch: Path, name: str | None = None) -> Path:
    """What the sync does: copy the original into a temporary location."""
    target = scratch / "borrowed" / (name or original.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(original, target)
    return target


def spec_for(drive, path: str, **kwargs) -> dict:
    return LocationSpec(drive_id=drive.pk, path=path, **kwargs).as_dict()


def consume(original_file: Path, source_location: dict | None, **kwargs):
    return tasks.consume_file(
        ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=original_file,
            source_location=source_location,
            **kwargs,
        ),
        None,
    )


class TestLocationSpec:
    def test_round_trip(self) -> None:
        modified = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
        spec = LocationSpec(
            drive_id=3,
            path="/a/b.pdf",
            external_id="X1",
            etag="e",
            ctag="c",
            size=12,
            source_hash="h",
            modified=modified,
        )
        assert LocationSpec.from_dict(spec.as_dict()) == spec

    def test_defaults(self) -> None:
        spec = LocationSpec.from_dict({"drive_id": 1, "path": "/x.pdf"})
        assert spec.external_id == ""
        assert spec.size is None
        assert spec.modified is None

    @pytest.mark.parametrize(
        ("data", "match"),
        [
            ("not a dict", "must be a dict"),
            (
                {"drive_id": 1, "path": "/x", "bogus": 1},
                "Unknown source_location keys: bogus",
            ),
            ({"path": "/x"}, "Invalid source_location"),
            ({"drive_id": 1, "path": "relative/x.pdf"}, "must be absolute"),
        ],
    )
    def test_invalid(self, data, match: str) -> None:
        with pytest.raises(IndexOnlyError, match=match):
            LocationSpec.from_dict(data)

    def test_consumable_document_pickles_with_location(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir)
        doc = ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=copy,
            source_location={"drive_id": 1, "path": "/x.pdf"},
        )
        restored = pickle.loads(pickle.dumps(doc))
        assert restored.source_location == {"drive_id": 1, "path": "/x.pdf"}
        assert is_index_only(restored)

    def test_regular_documents_are_not_index_only(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir)
        doc = ConsumableDocument(source=DocumentSource.ApiUpload, original_file=copy)
        assert doc.source_location is None
        assert not is_index_only(doc)


class TestBorrowedCopy:
    def test_scratch_and_tmp_dir_accepted(
        self,
        paperless_dirs: PaperlessDirs,
        settings: Settings,
        tmp_path: Path,
    ) -> None:
        settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"
        check_borrowed_copy(paperless_dirs.scratch_dir / "a" / "x.pdf")
        check_borrowed_copy(tmp_path / "sources-tmp" / "x.pdf")
        assert borrow_roots() == [
            (tmp_path / "sources-tmp").resolve(),
            paperless_dirs.scratch_dir.resolve(),
        ]

    def test_source_path_refused(
        self,
        paperless_dirs: PaperlessDirs,
        source_root: Path,
    ) -> None:
        with pytest.raises(IndexOnlyError, match="never the original in a source"):
            check_borrowed_copy(source_root / "Taxes" / "x.pdf")

    def test_root_itself_refused(self, paperless_dirs: PaperlessDirs) -> None:
        with pytest.raises(IndexOnlyError):
            check_borrowed_copy(paperless_dirs.scratch_dir)

    def test_traversal_refused(
        self,
        paperless_dirs: PaperlessDirs,
        source_root: Path,
    ) -> None:
        sneaky = paperless_dirs.scratch_dir / ".." / ".." / source_root.name / "x.pdf"
        with pytest.raises(IndexOnlyError):
            check_borrowed_copy(sneaky)

    def test_symlink_into_source_refused(
        self,
        paperless_dirs: PaperlessDirs,
        source_root: Path,
    ) -> None:
        original = source_root / "Taxes" / "x.pdf"
        original.write_bytes(b"%PDF-1.4")
        link = paperless_dirs.scratch_dir / "link.pdf"
        link.symlink_to(original)
        with pytest.raises(IndexOnlyError):
            check_borrowed_copy(link)


class TestPlugins:
    def test_barcode_and_collate_skipped(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir)
        doc = ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=copy,
            source_location=spec_for(drive, "/x.pdf"),
        )
        plugins = [CollatePlugin, BarcodePlugin, ConsumerPlugin]
        assert index_only_plugins(doc, plugins) == [ConsumerPlugin]
        assert plugins == [CollatePlugin, BarcodePlugin, ConsumerPlugin]

    def test_unknown_drive_refused(
        self,
        paperless_dirs: PaperlessDirs,
        db: None,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir)
        doc = ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=copy,
            source_location={"drive_id": 999, "path": "/x.pdf"},
        )
        with pytest.raises(IndexOnlyError, match="drive 999 does not exist"):
            index_only_plugins(doc, [ConsumerPlugin])

    def test_attach_location_ignores_regular_and_roots_versions(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir)
        root = Document.objects.create(
            title="t",
            checksum="c",
            mime_type="application/pdf",
        )
        regular = ConsumableDocument(
            source=DocumentSource.ApiUpload,
            original_file=copy,
        )
        assert attach_location(root, regular) is None
        assert not DocumentLocation.objects.exists()
        version = Document.objects.create(
            title="t",
            checksum="v",
            mime_type="application/pdf",
            root_document=root,
        )
        version_input = ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=copy,
            root_document_id=root.pk,
            source_location=spec_for(drive, "/x.pdf"),
        )
        location = attach_location(version, version_input)
        assert location.document == root
        assert location.sha256 == "v"


@pytest.mark.django_db
@pytest.mark.usefixtures("fake_progress_manager")
class TestIndexOnlyConsumption:
    def test_original_not_stored_and_untouched(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        original = source_root / "Taxes" / "Invoice 2026.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        make_readonly(source_root)
        before = (sha256(original), original.stat().st_mtime_ns)

        copy = borrow(original, paperless_dirs.scratch_dir)
        modified = datetime.datetime(2026, 3, 4, 5, 6, tzinfo=datetime.UTC)
        result = consume(
            copy,
            spec_for(
                drive,
                "/Taxes/Invoice 2026.pdf",
                external_id="ID-1",
                etag="etag-1",
                size=original.stat().st_size,
                source_hash="qxh",
                modified=modified,
            ),
        )

        document = Document.objects.get()
        assert result == {"document_id": document.pk}
        # No copy of the original in media/originals, archive/thumbnail as usual.
        assert document.filename is None
        assert files_below(paperless_dirs.originals_dir) == []
        assert document.thumbnail_path.is_file()
        assert document.title == "Invoice 2026"
        assert document.checksum == before[0]
        # The source file is unchanged and still there; the borrowed copy is gone.
        assert (sha256(original), original.stat().st_mtime_ns) == before
        assert not copy.exists()

        location = DocumentLocation.objects.get()
        assert location.document == document
        assert location.drive == drive
        assert location.path == "/Taxes/Invoice 2026.pdf"
        assert location.file_name == "Invoice 2026.pdf"
        assert location.external_id == "ID-1"
        assert location.etag == "etag-1"
        assert location.size == original.stat().st_size
        assert location.sha256 == document.checksum
        assert location.source_hash == "qxh"
        assert location.modified == modified
        assert location.status == DocumentLocation.Status.PRESENT
        assert location.last_seen is not None

    def test_image_gets_archive_but_no_original(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        source_root: Path,
    ) -> None:
        original = source_root / "scan.png"
        shutil.copy2(SIMPLE_PNG, original)
        make_readonly(source_root)
        checksum = sha256(original)

        consume(
            borrow(original, paperless_dirs.scratch_dir),
            spec_for(drive, "/scan.png"),
        )

        document = Document.objects.get()
        assert document.filename is None
        assert document.has_archive_version
        assert document.archive_path.is_file()
        assert files_below(paperless_dirs.originals_dir) == []
        assert sha256(original) == checksum

    def test_original_in_source_is_refused(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        # Even if a caller passes the original itself, nothing is consumed and
        # the file stays where it is (upstream would delete its input).
        original = source_root / "x.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        with pytest.raises(IndexOnlyError):
            consume(original, spec_for(drive, "/x.pdf"))
        assert original.is_file()
        assert not Document.objects.exists()
        assert not DocumentLocation.objects.exists()

    def test_item_that_is_already_indexed_fails(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        source_root: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        """A file never ends up with a second document."""
        original = source_root / "a.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        spec = spec_for(drive, "/a.pdf", external_id="SAME")
        consume(borrow(original, paperless_dirs.scratch_dir), spec)
        with pytest.raises(ConsumerError, match="already indexed"):
            consume(borrow(original, paperless_dirs.scratch_dir), spec)
        document = Document.objects.get()
        assert DocumentLocation.objects.get().document == document
        assert files_below(paperless_dirs.originals_dir) == []

    @pytest.mark.parametrize("delete_duplicates", [False, True])
    def test_duplicate_content_becomes_another_document(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        settings: Settings,
        source_root: Path,
        simple_digital_pdf_file: Path,
        delete_duplicates: bool,  # noqa: FBT001
    ) -> None:
        """Upstream's setting has no effect on files from sources (#188)."""
        settings.CONSUMER_DELETE_DUPLICATES = delete_duplicates
        first = source_root / "a.pdf"
        second = source_root / "copy of a.pdf"
        shutil.copy2(simple_digital_pdf_file, first)
        shutil.copy2(simple_digital_pdf_file, second)
        consume(borrow(first, paperless_dirs.scratch_dir), spec_for(drive, "/a.pdf"))
        borrowed = borrow(second, paperless_dirs.scratch_dir)
        consume(borrowed, spec_for(drive, "/copy of a.pdf"))
        documents = Document.objects.order_by("pk")
        assert [d.source_locations.get().path for d in documents] == [
            "/a.pdf",
            "/copy of a.pdf",
        ]
        assert len({d.checksum for d in documents}) == 1
        assert not borrowed.exists()
        assert second.is_file()
        assert first.is_file()
        assert files_below(paperless_dirs.originals_dir) == []

    @pytest.mark.parametrize("delete_duplicates", [False, True])
    def test_uploads_keep_upstream_duplicate_handling(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        settings: Settings,
        source_root: Path,
        simple_digital_pdf_file: Path,
        delete_duplicates: bool,  # noqa: FBT001
    ) -> None:
        settings.CONSUMER_DELETE_DUPLICATES = delete_duplicates
        original = source_root / "a.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        consume(borrow(original, paperless_dirs.scratch_dir), spec_for(drive, "/a.pdf"))
        indexed = Document.objects.get()
        result = consume(
            borrow(original, paperless_dirs.scratch_dir, "upload.pdf"),
            None,
        )
        if delete_duplicates:
            assert result["duplicate_of"] == indexed.pk
            assert Document.objects.count() == 1
        else:
            assert Document.objects.count() == 2
        assert DocumentLocation.objects.get().document == indexed
        assert original.is_file()

    def test_barcodes_never_split_an_indexed_file(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        settings: Settings,
        source_root: Path,
    ) -> None:
        settings.CONSUMER_ENABLE_BARCODES = True
        original = source_root / "batch.pdf"
        shutil.copy2(PATCH_T_MIDDLE, original)
        consume(
            borrow(original, paperless_dirs.scratch_dir),
            spec_for(drive, "/batch.pdf"),
        )
        document = Document.objects.get()
        assert document.source_locations.get().path == "/batch.pdf"
        assert original.is_file()

    def test_pre_consume_script_gets_the_copy(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        settings: Settings,
        source_root: Path,
        tmp_path: Path,
        simple_digital_pdf_file: Path,
    ) -> None:
        out = tmp_path / "env.txt"
        script = tmp_path / "pre.sh"
        script.write_text(
            f'#!/bin/sh\necho "$DOCUMENT_SOURCE_PATH|$DOCUMENT_WORKING_PATH" > {out}\n',
        )
        script.chmod(0o755)
        settings.PRE_CONSUME_SCRIPT = str(script)
        original = source_root / "x.pdf"
        shutil.copy2(simple_digital_pdf_file, original)

        consume(borrow(original, paperless_dirs.scratch_dir), spec_for(drive, "/x.pdf"))

        source_path, working_path = out.read_text().strip().split("|")
        scratch = str(paperless_dirs.scratch_dir.resolve())
        assert source_path.startswith(scratch)
        assert working_path.startswith(scratch)
        assert str(source_root) not in source_path + working_path

    def test_failed_consumption_leaves_no_location(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        source_root: Path,
        mocker,
        simple_digital_pdf_file: Path,
    ) -> None:
        original = source_root / "x.pdf"
        shutil.copy2(simple_digital_pdf_file, original)
        mocker.patch(
            "documents.consumer.ConsumerPlugin._write",
            side_effect=OSError("disk full"),
        )
        with pytest.raises(ConsumerError):
            consume(
                borrow(original, paperless_dirs.scratch_dir),
                spec_for(drive, "/x.pdf"),
            )
        assert not Document.objects.exists()
        assert not DocumentLocation.global_objects.exists()
        assert original.is_file()

    def test_regular_consumption_still_stores_the_original(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir)
        consume(copy, None)
        document = Document.objects.get()
        assert document.filename
        assert document.source_path.is_file()
        assert not DocumentLocation.objects.exists()
        assert not copy.exists()


@pytest.mark.django_db
class TestDateFromFileName:
    """A date in front of the file name is the creation date (#212)."""

    @pytest.fixture(autouse=True)
    def _parser_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Like an Office file or e-mail: its metadata has a date."""
        monkeypatch.setattr(
            RasterisedDocumentParser,
            "get_date",
            lambda _: datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
        )

    @pytest.mark.parametrize(
        ("name", "enabled", "expected"),
        [
            ("20241226_Bill.pdf", True, datetime.date(2024, 12, 26)),
            ("20241226_Bill.pdf", False, datetime.date(2020, 1, 1)),
            ("20241399_Bill.pdf", True, datetime.date(2020, 1, 1)),
        ],
    )
    @pytest.mark.parametrize("indexed", [True, False])
    def test_before_the_date_of_the_parser(
        self,
        paperless_dirs: PaperlessDirs,
        settings: Settings,
        drive,
        simple_digital_pdf_file: Path,
        name: str,
        expected: datetime.date,
        *,
        enabled: bool,
        indexed: bool,
    ) -> None:
        settings.SOURCES_DATE_FROM_FILENAME = enabled
        copy = borrow(simple_digital_pdf_file, paperless_dirs.scratch_dir, name)
        consume(copy, spec_for(drive, f"/{name}", external_id="1") if indexed else None)
        assert Document.objects.get().created == expected

    def test_given_date_wins(
        self,
        paperless_dirs: PaperlessDirs,
        simple_digital_pdf_file: Path,
    ) -> None:
        copy = borrow(
            simple_digital_pdf_file,
            paperless_dirs.scratch_dir,
            "20241226_Bill.pdf",
        )
        tasks.consume_file(
            ConsumableDocument(source=DocumentSource.ApiUpload, original_file=copy),
            DocumentMetadataOverrides(created=datetime.date(2022, 2, 2)),
        )
        assert Document.objects.get().created == datetime.date(2022, 2, 2)


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class TestGenericMimeType:
    """libmagic calls some Office files written by other tools
    ``application/octet-stream``; for indexed files the extension decides."""

    def doc(self, tmp_path: Path, drive, *, indexed: bool = True):
        path = tmp_path / "f.bin"
        path.write_bytes(b"\x00\x01binary")
        return ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=path,
            source_location=spec_for(drive, "/f.xlsx") if indexed else None,
        )

    @pytest.mark.parametrize(
        "generic",
        ["application/octet-stream", "application/zip", "application/x-zip-compressed"],
    )
    def test_generic_type_of_indexed_file_uses_extension(
        self,
        tmp_path: Path,
        drive,
        generic: str,
    ) -> None:
        doc = self.doc(tmp_path, drive)
        assert refine_mime_type(doc, "Map 1.xlsx", generic) == XLSX
        assert refine_mime_type(doc, "a.docx", generic).endswith(
            "wordprocessingml.document",
        )

    def test_specific_type_is_kept(self, tmp_path: Path, drive) -> None:
        doc = self.doc(tmp_path, drive)
        assert refine_mime_type(doc, "fake.xlsx", "application/pdf") == (
            "application/pdf"
        )

    def test_regular_consumption_is_unchanged(self, tmp_path: Path, drive) -> None:
        doc = self.doc(tmp_path, drive, indexed=False)
        assert refine_mime_type(doc, "a.xlsx", "application/octet-stream") == (
            "application/octet-stream"
        )

    @pytest.mark.parametrize("name", ["noext", "a.unknownext", "a.tar.gz"])
    def test_unknown_or_encoded_extension_is_kept(
        self,
        tmp_path: Path,
        drive,
        name: str,
    ) -> None:
        doc = self.doc(tmp_path, drive)
        assert refine_mime_type(doc, name, "application/octet-stream") == (
            "application/octet-stream"
        )

    def test_consumer_asks_parsers_for_the_extension_type(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        source_root: Path,
        mocker,
    ) -> None:
        original = source_root / "mapping_file.xlsx"
        original.write_bytes(b"\x00\x01\x02 not detectable")
        lookup = mocker.patch(
            "documents.consumer.get_parser_registry",
        ).return_value.get_parser_for_file
        lookup.return_value = None
        with pytest.raises(ConsumerError, match="Unsupported mime type"):
            consume(
                borrow(original, paperless_dirs.scratch_dir),
                spec_for(drive, "/mapping_file.xlsx"),
            )
        assert lookup.call_args.args[0] == XLSX
        assert not DocumentLocation.global_objects.exists()


def test_no_fork_code_writes_into_sources() -> None:
    """sources.consumer never opens, moves or deletes files itself."""
    text = (Path(__file__).resolve().parents[1] / "consumer.py").read_text()
    for forbidden in ("unlink", "rename", "replace(", "rmtree", "open(", "write_"):
        assert forbidden not in text, forbidden
