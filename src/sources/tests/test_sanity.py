"""The upstream sanity checker on mixed collections (#40)."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING
from typing import Any

import pytest

from documents.sanity_checker import check_sanity
from documents.utils import compute_checksum
from paperless_testing.factories import DocumentFactory
from sources.models import DocumentLocation
from sources.testing.factories import DocumentLocationFactory

if TYPE_CHECKING:
    from pathlib import Path

    from documents.models import Document
    from documents.sanity_checker import SanityCheckMessages

pytestmark = pytest.mark.django_db


@pytest.fixture
def thumbnail(thumbnail_webp_file: Path) -> Path:
    return thumbnail_webp_file


def with_thumbnail(doc: Document, thumbnail: Path) -> Document:
    doc.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(thumbnail, doc.thumbnail_path)
    return doc


@pytest.fixture
def upstream(paperless_dirs, simple_digital_pdf_file: Path, thumbnail: Path):
    """A healthy upstream document with a stored original."""
    target = paperless_dirs.originals_dir / "0000001.pdf"
    shutil.copy(simple_digital_pdf_file, target)
    doc = DocumentFactory(
        filename="0000001.pdf",
        checksum=compute_checksum(target),
        mime_type="application/pdf",
        content="upstream",
    )
    return with_thumbnail(doc, thumbnail)


@pytest.fixture
def indexed(paperless_dirs, thumbnail: Path) -> Document:
    """A healthy indexed document: thumbnail in media, original in a source."""
    doc = DocumentFactory(
        filename=None,
        checksum="a" * 64,
        mime_type="application/pdf",
        content="indexed",
    )
    DocumentLocationFactory(document=doc, sha256="a" * 64)
    return with_thumbnail(doc, thumbnail)


def texts(messages: SanityCheckMessages, pk: int | None) -> list[str]:
    return [m["message"] for m in messages[pk]]


def all_texts(messages: SanityCheckMessages) -> list[str]:
    return [m["message"] for _, entries in messages.iter_messages() for m in entries]


class TestMixedCollection:
    def test_no_false_alarms(self, upstream: Document, indexed: Document) -> None:
        messages = check_sanity()
        assert not messages.has_error, all_texts(messages)
        assert not messages.has_warning, all_texts(messages)
        assert texts(messages, indexed.pk) == []

    def test_upstream_checks_still_run(
        self,
        upstream: Document,
        indexed: Document,
    ) -> None:
        upstream.source_path.unlink()
        messages = check_sanity()
        assert "Original of document does not exist." in texts(messages, upstream.pk)
        assert texts(messages, indexed.pk) == []

    def test_thumbnail_of_indexed_document_is_still_checked(
        self,
        indexed: Document,
    ) -> None:
        indexed.thumbnail_path.unlink()
        messages = check_sanity()
        assert messages.has_error
        assert "Thumbnail of document does not exist." in texts(messages, indexed.pk)

    def test_nothing_is_fetched(self, indexed: Document) -> None:
        """The dummy drive has no registered adapter: any fetch would fail."""
        assert not check_sanity().has_error


class TestIndexedOriginal:
    def test_without_location_is_missing_original(
        self,
        paperless_dirs,
        thumbnail: Path,
    ) -> None:
        doc = with_thumbnail(DocumentFactory(filename=None, content="x"), thumbnail)
        messages = check_sanity()
        assert "Original of document does not exist." in texts(messages, doc.pk)

    @pytest.mark.parametrize(
        "status",
        [DocumentLocation.Status.DELETED, DocumentLocation.Status.UNREACHABLE],
    )
    def test_no_present_location_is_warning(
        self,
        indexed: Document,
        status: str,
    ) -> None:
        DocumentLocation.objects.filter(document=indexed).update(status=status)
        messages = check_sanity()
        assert not messages.has_error
        (message,) = texts(messages, indexed.pk)
        assert message.startswith("Original of document is no longer present")
        assert "last known" in message

    def test_one_present_location_is_enough(self, indexed: Document) -> None:
        DocumentLocationFactory(
            document=indexed,
            status=DocumentLocation.Status.DELETED,
        )
        assert texts(check_sanity(), indexed.pk) == []

    def test_only_inactive_drives_is_warning(self, indexed: Document) -> None:
        location = DocumentLocation.objects.get(document=indexed)
        location.drive.active = False
        location.drive.save()
        messages = check_sanity()
        assert not messages.has_error
        (message,) = texts(messages, indexed.pk)
        assert "inactive source drives" in message

    def test_changed_source_file_is_warning(self, indexed: Document) -> None:
        DocumentLocation.objects.filter(document=indexed).update(sha256="b" * 64)
        messages = check_sanity()
        assert not messages.has_error
        (message,) = texts(messages, indexed.pk)
        assert "differs from the indexed content" in message

    def test_new_version_of_a_changed_file(
        self,
        indexed: Document,
        thumbnail: Path,
    ) -> None:
        version = with_thumbnail(
            DocumentFactory(root_document=indexed, version_index=1, filename=None),
            thumbnail,
        )
        DocumentLocation.objects.update(sha256=version.checksum)
        assert version.checksum != indexed.checksum
        messages = check_sanity()
        assert not messages.has_error
        assert not messages.has_warning

    def test_unknown_hash_is_not_compared(self, indexed: Document) -> None:
        DocumentLocation.objects.filter(document=indexed).update(sha256="")
        assert texts(check_sanity(), indexed.pk) == []

    def test_stored_original_wins_over_location(self, upstream: Document) -> None:
        """A document with a stored original and a location: the file is checked."""
        DocumentLocationFactory(document=upstream, sha256="c" * 64)
        upstream.source_path.unlink()
        messages = check_sanity()
        assert "Original of document does not exist." in texts(messages, upstream.pk)

    def test_queries_only_for_indexed_documents(
        self,
        upstream: Document,
        django_assert_max_num_queries,
    ) -> None:
        for i in range(3):
            DocumentFactory(filename=f"{i}.pdf", content="x")
        # documents + GeneralConfig + two location consistency queries;
        # no query per upstream document.
        with django_assert_max_num_queries(6):
            check_sanity()


class TestLocationConsistency:
    def test_trashed_together_is_fine(self, indexed: Document) -> None:
        indexed.delete()
        assert DocumentLocation.objects.filter(document=indexed).count() == 0
        messages = check_sanity()
        assert not any("trash" in t for t in all_texts(messages))

    def test_active_location_of_trashed_document(self, indexed: Document) -> None:
        indexed.delete()
        DocumentLocation.global_objects.filter(document=indexed).update(
            deleted_at=None,
        )
        messages = check_sanity()
        assert any(
            "is active, but its document is in the trash" in t
            for t in texts(messages, indexed.pk)
        )

    def test_trashed_location_of_active_document(self, indexed: Document) -> None:
        location: Any = DocumentLocation.objects.get(document=indexed)
        location.delete()
        messages = check_sanity()
        assert any(
            "is in the trash, but its document is not" in t
            for t in texts(messages, indexed.pk)
        )
