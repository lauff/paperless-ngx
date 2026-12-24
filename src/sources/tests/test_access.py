"""Central access to originals (sources.access)."""

from __future__ import annotations

import io
import os
import threading
import time
from typing import TYPE_CHECKING

import pytest

from paperless_testing.factories import DocumentFactory
from sources import access
from sources.access import OriginalMissing
from sources.access import OriginalUnavailable
from sources.access import SourceTemporarilyUnavailable
from sources.access import cleanup_tmp_dir
from sources.access import complete_file_response
from sources.access import is_external
from sources.access import local_original
from sources.access import open_original
from sources.access import original_file
from sources.access import original_size
from sources.access import release_leases
from sources.access import releases_leases
from sources.access import resolve_original
from sources.access import stream_size
from sources.access import unavailable
from sources.checks import tmp_dir_check
from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UnknownAdapter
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

    def test_versions(self, tmp_root: Path) -> None:
        """The file in the source is the newest version, older ones are gone."""
        root, loc, _ = make_external(b"newest")
        old = DocumentFactory(root_document=root, version_index=1, filename=None)
        new = DocumentFactory(root_document=root, version_index=2, filename=None)
        assert access.is_external(old)
        assert access.is_external(new)
        with original_file(new) as path:
            assert path.read_bytes() == b"newest"
        with open_original(new) as stream:
            assert stream.read() == b"newest"
        assert access.original_size(new) == loc.size
        with pytest.raises(OriginalMissing), original_file(old):
            pass  # pragma: no cover
        with pytest.raises(OriginalMissing):
            open_original(old)
        assert access.original_size(old) is None
        new.delete()
        with original_file(old) as path:
            assert path.read_bytes() == b"newest"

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


# --------------------------------------------------------------------------
# Leases (#37)
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("adapter_registered")
class TestLocalOriginal:
    @pytest.fixture(autouse=True)
    def _release(self) -> Iterator[None]:
        release_leases()
        yield
        release_leases()

    def test_upstream_document_needs_no_query(
        self,
        paperless_dirs,
        django_assert_num_queries,
    ) -> None:
        doc = DocumentFactory(filename="0000003.pdf")
        with django_assert_num_queries(0):
            assert local_original(doc) == doc.source_path

    def test_document_with_stored_original_is_not_external(
        self,
        tmp_root: Path,
    ) -> None:
        """A stored upstream original wins over locations (duplicates)."""
        doc, _, _ = make_external(document=DocumentFactory(filename="stored.pdf"))
        assert not is_external(doc)
        assert local_original(doc) == doc.source_path

    def test_external_returns_private_copy(self, tmp_root: Path) -> None:
        doc, _, backend = make_external(b"leased bytes")
        before = backend.snapshot()
        path = local_original(doc)
        assert path.read_bytes() == b"leased bytes"
        assert path.name == "doc.pdf"
        assert tmp_root / access.LEASES_DIR in path.parents
        assert backend.snapshot() == before

    def test_repeated_calls_reuse_the_copy(self, tmp_root: Path) -> None:
        doc, _, _ = make_external()
        first = local_original(doc)
        second = local_original(doc)
        assert first == second
        assert BackendDummyAdapter.fetch_calls == 1

    def test_removed_copy_is_fetched_again(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"again")
        first = local_original(doc)
        first.unlink()
        second = local_original(doc)
        assert second.read_bytes() == b"again"
        assert BackendDummyAdapter.fetch_calls == 2

    def test_release_removes_copies(self, tmp_root: Path) -> None:
        doc1, _, _ = make_external(b"one")
        doc2, _, _ = make_external(b"two")
        paths = [local_original(doc1), local_original(doc2)]
        assert release_leases() == 2
        assert not any(p.exists() for p in paths)
        assert not any(p.parent.exists() for p in paths)
        assert release_leases() == 0

    def test_threads_have_separate_leases(
        self,
        tmp_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc, _, _ = make_external(b"threaded")
        mine = local_original(doc)
        real_ident = threading.get_ident()
        # Simulate another thread (SQLite test databases are not shared
        # between threads).
        monkeypatch.setattr(access.threading, "get_ident", lambda: real_ident + 1)
        theirs = local_original(doc)
        assert theirs != mine
        assert BackendDummyAdapter.fetch_calls == 2
        assert release_leases() == 1
        assert not theirs.exists()
        assert mine.exists(), "another thread must not release my lease"
        monkeypatch.setattr(access.threading, "get_ident", lambda: real_ident)
        assert release_leases() == 1

    def test_unavailable_raises_file_not_found(self, tmp_root: Path) -> None:
        doc, _, backend = make_external()
        backend.delete("/Folder/doc.pdf")
        with pytest.raises(OriginalUnavailable) as exc_info:
            local_original(doc)
        assert isinstance(exc_info.value, FileNotFoundError)

    def test_unavailable_missing_ok(self, tmp_root: Path) -> None:
        doc, _, backend = make_external()
        backend.delete("/Folder/doc.pdf")
        path = local_original(doc, missing_ok=True)
        assert path == doc.source_path
        assert not path.exists()

    def test_old_leases_are_pruned(
        self,
        tmp_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc1, _, _ = make_external(b"old")
        doc2, _, _ = make_external(b"new")
        old = local_original(doc1)
        monkeypatch.setattr(access, "LEASE_MAX_AGE_SECONDS", -1)
        new = local_original(doc2)
        assert not old.exists()
        assert new.exists()
        # The pruned lease is forgotten and fetched again on demand.
        assert local_original(doc1).read_bytes() == b"old"

    def test_cleanup_tmp_dir_handles_leases(
        self,
        tmp_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc, _, _ = make_external()
        path = local_original(doc)
        assert cleanup_tmp_dir(max_age_seconds=0) == 0
        assert path.exists(), "fresh leases survive the startup cleanup"
        monkeypatch.setattr(access, "LEASE_MAX_AGE_SECONDS", -1)
        assert cleanup_tmp_dir() == 1
        assert not path.exists()

    def test_decorator_releases_on_return_and_error(self, tmp_root: Path) -> None:
        doc, _, _ = make_external()
        seen: list[Path] = []

        @releases_leases
        def work(*, fail: bool) -> str:
            seen.append(local_original(doc))
            if fail:
                raise ValueError
            return "done"

        assert work(fail=False) == "done"
        assert not seen[-1].exists()
        with pytest.raises(ValueError):
            work(fail=True)
        assert not seen[-1].exists()

    @pytest.mark.parametrize("signal", ["task_postrun", "request_finished"])
    def test_released_at_end_of_task_and_request(
        self,
        tmp_root: Path,
        signal: str,
    ) -> None:
        from celery.signals import task_postrun
        from django.core.signals import request_finished

        doc, _, _ = make_external()
        path = local_original(doc)
        {"task_postrun": task_postrun, "request_finished": request_finished}[
            signal
        ].send(sender=None)
        assert not path.exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("adapter_registered")
class TestResolveOriginal:
    @pytest.fixture(autouse=True)
    def _release(self) -> Iterator[None]:
        yield
        release_leases()

    def test_existing_path_is_kept(self, tmp_root: Path, tmp_path: Path) -> None:
        doc, _, _ = make_external()
        working_copy = tmp_path / "working.pdf"
        working_copy.write_bytes(b"x")
        assert resolve_original(doc, working_copy) == working_copy
        assert BackendDummyAdapter.fetch_calls == 0

    def test_indexed_document_is_leased(self, tmp_root: Path) -> None:
        doc, _, _ = make_external(b"via workflow")
        resolved = resolve_original(doc, doc.source_path)
        assert resolved is not None
        assert resolved.read_bytes() == b"via workflow"

    def test_non_document_keeps_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.pdf"
        assert resolve_original(object(), missing) == missing
        assert resolve_original(object(), None) is None


@pytest.mark.django_db
@pytest.mark.usefixtures("tmp_root", "adapter_registered")
class TestOriginalSize:
    def test_upstream(self, paperless_dirs) -> None:
        doc = DocumentFactory(filename="0000004.pdf")
        doc.source_path.parent.mkdir(parents=True, exist_ok=True)
        doc.source_path.write_bytes(b"12345")
        assert original_size(doc) == 5

    def test_upstream_missing(self, paperless_dirs) -> None:
        assert original_size(DocumentFactory(filename="nope.pdf")) is None

    def test_external_uses_location_without_fetch(self) -> None:
        doc, loc, _ = make_external(b"123")
        loc.size = 4711
        loc.save()
        assert original_size(doc) == 4711
        assert BackendDummyAdapter.fetch_calls == 0

    def test_external_without_present_location(self) -> None:
        doc, loc, _ = make_external()
        loc.status = DocumentLocation.Status.DELETED
        loc.save()
        assert original_size(doc) is None


class _RemoteRaw(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)
        self.size = len(data)

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[override]
        chunk = self._data.read(len(b))
        b[: len(chunk)] = chunk
        return len(chunk)


class TestStreamSize:
    def test_buffered_remote_stream(self) -> None:
        assert stream_size(io.BufferedReader(_RemoteRaw(b"abcdef"))) == 6

    def test_raw_stream(self) -> None:
        assert stream_size(_RemoteRaw(b"abc")) == 3

    def test_unknown(self) -> None:
        assert stream_size(io.BytesIO(b"abc")) is None

    def test_bool_is_not_a_size(self) -> None:
        stream = io.BytesIO()
        stream.size = True  # type: ignore[attr-defined]
        assert stream_size(stream) is None

    def test_complete_file_response_adds_length(self) -> None:
        from django.http import FileResponse

        stream = io.BufferedReader(_RemoteRaw(b"abcdef"))
        response = FileResponse(stream, content_type="application/pdf")
        assert "Content-Length" not in response
        complete_file_response(response, stream)
        assert response["Content-Length"] == "6"

    def test_complete_file_response_keeps_django_length(self, tmp_path) -> None:
        from django.http import FileResponse

        file = tmp_path / "f.bin"
        file.write_bytes(b"1234")
        with file.open("rb") as stream:
            response = FileResponse(stream)
            stream.size = 99  # type: ignore[attr-defined]
            complete_file_response(response, stream)
            assert response["Content-Length"] == "4"


# --------------------------------------------------------------------------
# Missing vs. temporarily unavailable (#44)
# --------------------------------------------------------------------------


def _failing(exc: Exception):
    def fail(self, item):
        raise exc

    return fail


@pytest.mark.django_db
@pytest.mark.usefixtures("tmp_root", "adapter_registered")
class TestUnavailableKinds:
    def test_deleted_file_is_missing(self) -> None:
        doc, _, backend = make_external()
        backend.delete("/Folder/doc.pdf")
        with pytest.raises(OriginalMissing) as excinfo:
            open_original(doc)
        assert isinstance(excinfo.value, FileNotFoundError)
        assert not isinstance(excinfo.value, SourceTemporarilyUnavailable)

    def test_no_present_location_is_missing(self) -> None:
        doc, loc, _ = make_external()
        loc.status = DocumentLocation.Status.DELETED
        loc.save()
        with pytest.raises(OriginalMissing):
            open_original(doc)

    def test_unreachable_is_temporary(self) -> None:
        doc, _, backend = make_external()
        backend.available = False
        with pytest.raises(SourceTemporarilyUnavailable) as excinfo:
            open_original(doc)
        exc = excinfo.value
        assert not isinstance(exc, FileNotFoundError)
        assert exc.status_code == 503
        assert exc.wait == access.DEFAULT_RETRY_AFTER_SECONDS
        assert "unavailable" in str(exc.detail)
        assert "Folder" not in str(exc.detail), "no adapter details in responses"

    def test_one_unreachable_one_deleted_is_temporary(self) -> None:
        """The file may still exist in the unreachable source."""
        doc, _, gone = make_external(priority=10)
        _, _, down = make_external(priority=20, document=doc)
        gone.delete("/Folder/doc.pdf")
        down.available = False
        with pytest.raises(SourceTemporarilyUnavailable):
            open_original(doc)

    def test_throttled_uses_largest_retry_after(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc, _, _ = make_external(priority=10)
        make_external(priority=20, document=doc)
        hints = iter([Throttled(12.2), Throttled(3)])
        monkeypatch.setattr(
            BackendDummyAdapter,
            "open_stream",
            lambda self, item: (_ for _ in ()).throw(next(hints)),
        )
        with pytest.raises(SourceTemporarilyUnavailable) as excinfo:
            open_original(doc)
        assert excinfo.value.wait == 13

    def test_auth_expired_marks_account(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sources.models import SourceAccount

        doc, loc, _ = make_external()
        monkeypatch.setattr(
            BackendDummyAdapter,
            "open_stream",
            _failing(AuthExpired("token expired")),
        )
        with pytest.raises(SourceTemporarilyUnavailable):
            open_original(doc)
        account = SourceAccount.objects.get(pk=loc.drive.account_id)
        assert account.status == SourceAccount.Status.REAUTH_REQUIRED
        assert account.status_message == "token expired"

    def test_original_file_raises_the_same_kinds(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        doc, _, backend = make_external()
        backend.available = False
        with pytest.raises(SourceTemporarilyUnavailable):
            with original_file(doc):
                pass  # pragma: no cover
        backend.available = True
        backend.delete("/Folder/doc.pdf")
        with pytest.raises(OriginalMissing):
            with original_file(doc):
                pass  # pragma: no cover

    def test_missing_ok_covers_both_kinds(self) -> None:
        doc, _, backend = make_external()
        backend.available = False
        assert local_original(doc, missing_ok=True) == doc.source_path

    def test_unavailable_factory(self) -> None:
        doc, _, _ = make_external()
        assert isinstance(unavailable(doc, []), OriginalMissing)
        assert isinstance(
            unavailable(doc, [("a", ItemNotFound("x")), ("b", FileNotFoundError())]),
            OriginalMissing,
        )
        for exc in (SourceUnavailable("x"), PermissionError(), UnknownAdapter("x")):
            assert isinstance(
                unavailable(doc, [("a", exc)]),
                SourceTemporarilyUnavailable,
            )
