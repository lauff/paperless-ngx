"""Central access to originals (sources.access)."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import pytest

from paperless_testing.factories import DocumentFactory
from sources import access
from sources.access import OriginalUnavailable
from sources.access import cleanup_tmp_dir
from sources.access import is_external
from sources.access import open_original
from sources.access import original_file
from sources.checks import tmp_dir_check
from sources.models import DocumentLocation
from sources.registry import registry
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_django.fixtures import Settings

    from documents.models import Document


class BackendDummyAdapter(DummyAdapter):
    """Dummy adapter that finds its backend by drive external_id."""

    type_key = "dummy-access"
    backends: dict[str, DummyBackend] = {}
    fetch_calls = 0

    @property
    def backend(self) -> DummyBackend:
        return self.backends[self.drive.external_id]

    def fetch(self, item):
        type(self).fetch_calls += 1
        return super().fetch(item)


@pytest.fixture
def tmp_root(settings: Settings, tmp_path: Path) -> Path:
    settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"
    settings.SOURCES_CACHE_MAX_MB = 0
    return tmp_path / "sources-tmp"


@pytest.fixture
def adapter_registered() -> Iterator[type[BackendDummyAdapter]]:
    BackendDummyAdapter.backends = {}
    BackendDummyAdapter.fetch_calls = 0
    registry.register(BackendDummyAdapter)
    yield BackendDummyAdapter
    registry.unregister(BackendDummyAdapter.type_key)


def make_external(
    content: bytes = b"original content",
    *,
    priority: int = 100,
    document: Document | None = None,
    drive_name: str | None = None,
) -> tuple[Document, DocumentLocation, DummyBackend]:
    backend = DummyBackend()
    ext_id = backend.create("/Folder/doc.pdf", content)
    drive = SourceDriveFactory(
        account__adapter_type=BackendDummyAdapter.type_key,
        priority=priority,
        **({"external_id": drive_name} if drive_name else {}),
    )
    BackendDummyAdapter.backends[drive.external_id] = backend
    document = document or DocumentFactory(filename=None)
    loc = DocumentLocationFactory(
        document=document,
        drive=drive,
        external_id=ext_id,
        path="/Folder/doc.pdf",
        etag=f"{ext_id}.1",
    )
    return document, loc, backend


@pytest.mark.django_db
@pytest.mark.usefixtures("tmp_root", "adapter_registered")
class TestUpstreamDocuments:
    def test_not_external(self) -> None:
        assert not is_external(DocumentFactory())

    def test_unsaved_document_not_external(self) -> None:
        assert not is_external(DocumentFactory.build())

    def test_original_file_is_source_path(self, paperless_dirs) -> None:
        doc = DocumentFactory(filename="0000001.pdf", mime_type="application/pdf")
        doc.source_path.parent.mkdir(parents=True, exist_ok=True)
        doc.source_path.write_bytes(b"upstream")
        with original_file(doc) as path:
            assert path == doc.source_path
            assert path.read_bytes() == b"upstream"
        assert doc.source_path.exists(), "upstream original must never be removed"

    def test_open_original_matches_source_file(self, paperless_dirs) -> None:
        doc = DocumentFactory(filename="0000002.pdf", mime_type="application/pdf")
        doc.source_path.parent.mkdir(parents=True, exist_ok=True)
        doc.source_path.write_bytes(b"upstream stream")
        with open_original(doc) as stream, doc.source_file as expected:
            assert stream.read() == expected.read()

    def test_missing_upstream_file_behaves_like_source_path(
        self,
        paperless_dirs,
    ) -> None:
        doc = DocumentFactory(filename="missing.pdf")
        with pytest.raises(FileNotFoundError):
            open_original(doc)
        with original_file(doc) as path:
            assert not path.exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("adapter_registered")
class TestExternalDocuments:
    def test_is_external(self, tmp_root: Path) -> None:
        doc, _, _ = make_external()
        assert is_external(doc)

    def test_original_file_fetches_and_removes_copy(self, tmp_root: Path) -> None:
        doc, _, backend = make_external(b"remote bytes")
        before = backend.snapshot()
        with original_file(doc) as path:
            assert path.read_bytes() == b"remote bytes"
            assert tmp_root in path.parents
            assert path.name == "doc.pdf"
        assert not path.exists()
        assert backend.snapshot() == before

    def test_copy_removed_on_exception(self, tmp_root: Path) -> None:
        doc, _, _ = make_external()
        with pytest.raises(ZeroDivisionError):
            with original_file(doc) as path:
                _ = 1 / 0
        assert not path.exists()
        assert BackendDummyAdapter.fetch_calls == 1, (
            "caller errors must not cause a fallback"
        )

    def test_open_original_streams(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"stream me")
        with open_original(doc) as stream:
            assert stream.read() == b"stream me"
        assert not tmp_root.exists() or list(tmp_root.iterdir()) == []

    def test_preferred_location_by_priority(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"slow copy", priority=50)
        make_external(b"fast copy", priority=10, document=doc)
        with original_file(doc) as path:
            assert path.read_bytes() == b"fast copy"
        with open_original(doc) as stream:
            assert stream.read() == b"fast copy"

    def test_fallback_when_preferred_unreachable(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"backup", priority=50)
        _, _, preferred = make_external(b"primary", priority=10, document=doc)
        preferred.available = False
        with original_file(doc) as path:
            assert path.read_bytes() == b"backup"
        with open_original(doc) as stream:
            assert stream.read() == b"backup"

    def test_fallback_when_preferred_file_gone(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"backup", priority=50)
        _, _, preferred = make_external(b"primary", priority=10, document=doc)
        preferred.delete("/Folder/doc.pdf")
        with original_file(doc) as path:
            assert path.read_bytes() == b"backup"

    def test_fallback_when_adapter_unknown(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"backup", priority=50)
        loc = DocumentLocationFactory(
            document=doc,
            drive__account__adapter_type="gone",
            drive__priority=1,
        )
        assert access.present_locations(doc).first() == loc
        with original_file(doc) as path:
            assert path.read_bytes() == b"backup"

    def test_all_locations_unavailable(self, tmp_root: Path) -> None:
        doc, _, backend = make_external()
        backend.available = False
        with pytest.raises(OriginalUnavailable, match="unavailable") as excinfo:
            with original_file(doc):
                pass  # pragma: no cover
        assert len(excinfo.value.errors) == 1
        with pytest.raises(OriginalUnavailable):
            open_original(doc)

    def test_no_present_location(self, tmp_root: Path) -> None:
        doc, loc, _ = make_external()
        loc.status = DocumentLocation.Status.DELETED
        loc.save()
        with pytest.raises(OriginalUnavailable, match="no present location"):
            with original_file(doc):
                pass  # pragma: no cover


@pytest.mark.django_db
@pytest.mark.usefixtures("adapter_registered")
class TestFetchCache:
    @pytest.fixture(autouse=True)
    def _cache_on(self, settings: Settings, tmp_root: Path) -> None:
        settings.SOURCES_CACHE_MAX_MB = 1
        settings.SOURCES_CACHE_TTL_SECONDS = 300

    def test_second_access_uses_cache(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"cache me")
        with original_file(doc) as first:
            assert first.read_bytes() == b"cache me"
        with original_file(doc) as second:
            assert second.read_bytes() == b"cache me"
        assert first == second
        assert BackendDummyAdapter.fetch_calls == 1
        assert (tmp_root / "cache") in second.parents

    def test_changed_version_is_not_served_from_cache(self, tmp_root: Path) -> None:
        doc, loc, backend = make_external(b"v1")
        with original_file(doc):
            pass
        backend.modify("/Folder/doc.pdf", b"v2")
        loc.etag = "new-etag"
        loc.save()
        with original_file(doc) as path:
            assert path.read_bytes() == b"v2"
        assert BackendDummyAdapter.fetch_calls == 2

    def test_expired_entries_refetched(
        self,
        settings: Settings,
        tmp_root: Path,
    ) -> None:
        doc, _, _ = make_external(b"old")
        with original_file(doc) as path:
            cached = path
        past = time.time() - 1000
        os.utime(cached, (past, past))
        with original_file(doc):
            pass
        assert BackendDummyAdapter.fetch_calls == 2

    def test_size_limit_evicts_oldest(self, tmp_root: Path) -> None:
        big = b"x" * 700_000
        doc1, _, _ = make_external(big)
        doc2, _, _ = make_external(big)
        with original_file(doc1) as p1:
            pass
        past = time.time() - 10
        os.utime(p1, (past, past))
        with original_file(doc2) as p2:
            pass
        assert not p1.exists()
        assert p2.exists()

    def test_file_larger_than_cache_is_not_cached(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"y" * 1_500_000)
        with original_file(doc) as path:
            assert path.read_bytes() == b"y" * 1_500_000
            assert (tmp_root / "cache") not in path.parents
        assert not path.exists()

    def test_clear(self, tmp_root: Path) -> None:
        doc, _, _ = make_external()
        with original_file(doc):
            pass
        access._cache.clear()
        assert not (tmp_root / "cache").exists()

    def test_evict_removes_empty_folders(self, tmp_root: Path) -> None:
        (tmp_root / "cache" / "empty").mkdir(parents=True)
        access._cache.evict()
        assert not (tmp_root / "cache" / "empty").exists()


class TestCleanupTmpDir:
    def test_removes_only_old_entries(self, tmp_root: Path) -> None:
        tmp_root.mkdir(parents=True)
        old_dir = tmp_root / "fetch-old"
        old_dir.mkdir()
        (old_dir / "f.pdf").write_bytes(b"x")
        old_file = tmp_root / "stale.part"
        old_file.write_bytes(b"x")
        new_dir = tmp_root / "fetch-new"
        new_dir.mkdir()
        past = time.time() - 7 * 3600
        for p in (old_dir, old_file):
            os.utime(p, (past, past))
        assert cleanup_tmp_dir() == 2
        assert not old_dir.exists()
        assert not old_file.exists()
        assert new_dir.exists()

    def test_symlinks_are_unlinked_not_followed(
        self,
        tmp_root: Path,
        tmp_path: Path,
    ) -> None:
        tmp_root.mkdir(parents=True)
        precious = tmp_path / "precious"
        precious.mkdir()
        (precious / "original.pdf").write_bytes(b"keep")
        (tmp_root / "link").symlink_to(precious)
        cleanup_tmp_dir()
        assert (precious / "original.pdf").read_bytes() == b"keep"
        assert not (tmp_root / "link").exists()

    def test_missing_dir(self, tmp_root: Path) -> None:
        assert cleanup_tmp_dir() == 0

    def test_borrowed_copies_survive_with_old_mtime(self, tmp_root: Path) -> None:
        # Queued copies carry the source file's (old) mtime; only their
        # creation time counts, with a long grace period.
        borrowed = tmp_root / "borrowed"
        borrowed.mkdir(parents=True)
        copy = borrowed / "abc.pdf"
        copy.write_bytes(b"x")
        past = time.time() - 365 * 24 * 3600
        os.utime(copy, (past, past))
        os.utime(borrowed, (past, past))
        assert cleanup_tmp_dir() == 0
        assert copy.exists()

    def test_borrowed_copies_expire(self, tmp_root: Path) -> None:
        borrowed = tmp_root / "borrowed"
        borrowed.mkdir(parents=True)
        (borrowed / "abc.pdf").write_bytes(b"x")
        (borrowed / "stray").mkdir()
        assert cleanup_tmp_dir(borrowed_max_age_seconds=0) == 2
        assert borrowed.is_dir()
        assert list(borrowed.iterdir()) == []


class TestTmpDirCheck:
    def test_default_ok(self, settings: Settings, tmp_path: Path) -> None:
        settings.SOURCES_TMP_DIR = tmp_path / "scratch" / "sources"
        settings.MEDIA_ROOT = tmp_path / "media"
        settings.CONSUMPTION_DIR = tmp_path / "consume"
        settings.DATA_DIR = tmp_path / "data"
        assert tmp_dir_check() == []

    @pytest.mark.parametrize("name", ["MEDIA_ROOT", "CONSUMPTION_DIR", "DATA_DIR"])
    def test_overlap_is_error(
        self,
        settings: Settings,
        tmp_path: Path,
        name: str,
    ) -> None:
        settings.MEDIA_ROOT = tmp_path / "media"
        settings.CONSUMPTION_DIR = tmp_path / "consume"
        settings.DATA_DIR = tmp_path / "data"
        setattr(settings, name, tmp_path / "shared")
        settings.SOURCES_TMP_DIR = tmp_path / "shared" / "tmp"
        errors = tmp_dir_check()
        assert [e.id for e in errors] == ["sources.E001"]
        assert name in errors[0].msg
