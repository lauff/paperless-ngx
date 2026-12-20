"""Unit tests for the SourceAdapter interface, its data classes and errors."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from typing import BinaryIO

import pytest

from sources.adapters import Capabilities
from sources.adapters import ChangeBatch
from sources.adapters import ChangeType
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.adapters import normalize_path
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceError
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UploadNotSupported
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.dummy import DummyDrive

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings


class MinimalAdapter(SourceAdapter):
    """Implements only the abstract methods, to test the base defaults."""

    type_key = "minimal"
    display_name = "Minimal"

    def __init__(self, drive: object, content: bytes = b"data") -> None:
        super().__init__(drive)
        self.content = content
        self.opened = 0

    def changes(self, cursor: str | None) -> ChangeBatch:
        return ChangeBatch(events=[], cursor="c", reset=cursor is None)

    def open_stream(self, item: SourceItem) -> BinaryIO:
        if item.external_id == "missing":
            raise ItemNotFound(item.external_id)
        self.opened += 1
        return io.BytesIO(self.content)

    def exists(self, item: SourceItem) -> bool:
        return item.external_id != "missing"


class TestNormalizePath:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("a/b.pdf", "/a/b.pdf", id="relative"),
            pytest.param("/a/b.pdf", "/a/b.pdf", id="already-normal"),
            pytest.param("//a//b.pdf", "/a/b.pdf", id="double-slashes"),
            pytest.param("/a/./b.pdf", "/a/b.pdf", id="dot"),
            pytest.param("/a/x/../b.pdf", "/a/b.pdf", id="dotdot-inside"),
            pytest.param("\\a\\b.pdf", "/a/b.pdf", id="backslashes"),
            pytest.param("/a/b/", "/a/b", id="trailing-slash"),
            pytest.param("", "/", id="empty"),
            pytest.param("/", "/", id="root"),
            pytest.param("/Ä ö/ü ß.pdf", "/Ä ö/ü ß.pdf", id="unicode"),
        ],
    )
    def test_normalize(self, raw: str, expected: str) -> None:
        assert normalize_path(raw) == expected

    @pytest.mark.parametrize("raw", ["../a", "/../a", "/a/../../b", "a/b/../../../c"])
    def test_leaving_root_is_rejected(self, raw: str) -> None:
        with pytest.raises(ValueError, match="leaves the source root"):
            normalize_path(raw)


class TestDataClasses:
    def test_item_name_and_parent(self) -> None:
        item = SourceItem(external_id="1", path="/Finance/2024/invoice.pdf")
        assert item.name == "invoice.pdf"
        assert item.parent == "/Finance/2024"
        assert SourceItem(external_id="2", path="/top.pdf").parent == "/"

    def test_item_is_immutable_and_hashable(self) -> None:
        item = SourceItem(external_id="1", path="/a.pdf", extra={"k": "v"})
        with pytest.raises(AttributeError):
            item.path = "/b.pdf"  # type: ignore[misc]
        assert hash(item) == hash(SourceItem(external_id="1", path="/a.pdf"))

    def test_change_type_values(self) -> None:
        assert [t.value for t in ChangeType] == [
            "created",
            "modified",
            "moved",
            "deleted",
        ]

    def test_capabilities_defaults(self) -> None:
        caps = Capabilities()
        assert not caps.push_notifications
        assert not caps.stable_ids
        assert not caps.upload
        assert caps.streaming


class TestBaseAdapterDefaults:
    @pytest.fixture(autouse=True)
    def _tmp(self, settings: Settings, tmp_path: Path) -> None:
        settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"

    def test_cannot_instantiate_abstract(self) -> None:
        with pytest.raises(TypeError):
            SourceAdapter(object())  # type: ignore[abstract]

    def test_default_fetch_copies_to_tmp_and_removes(self, tmp_path: Path) -> None:
        adapter = MinimalAdapter(object(), content=b"x" * 3_000_000)
        item = SourceItem(external_id="1", path="/Folder/scan.pdf")
        with adapter.fetch(item) as path:
            assert path.name == "scan.pdf"
            assert (tmp_path / "sources-tmp") in path.parents
            assert path.read_bytes() == b"x" * 3_000_000
        assert not path.exists()
        assert not path.parent.exists()

    def test_default_fetch_removes_on_error(self) -> None:
        adapter = MinimalAdapter(object())
        item = SourceItem(external_id="1", path="/scan.pdf")
        with pytest.raises(KeyError):
            with adapter.fetch(item) as path:
                raise KeyError("fail")
        assert not path.exists()

    def test_default_fetch_missing_item_leaves_nothing(self, tmp_path: Path) -> None:
        adapter = MinimalAdapter(object())
        with pytest.raises(ItemNotFound):
            with adapter.fetch(SourceItem(external_id="missing", path="/m.pdf")):
                pass  # pragma: no cover
        assert list((tmp_path / "sources-tmp").iterdir()) == []

    def test_default_fetch_with_empty_name(self) -> None:
        adapter = MinimalAdapter(object())
        with adapter.fetch(SourceItem(external_id="1", path="/")) as path:
            assert path.name == "original"

    def test_upload_not_supported_by_default(self, tmp_path: Path) -> None:
        adapter = MinimalAdapter(object())
        file = tmp_path / "f.pdf"
        file.write_bytes(b"x")
        with pytest.raises(UploadNotSupported):
            adapter.upload("/", "f.pdf", file)

    def test_native_path_not_understood_by_default(self) -> None:
        assert MinimalAdapter(object()).native_to_source_path("/mnt/x") is None

    def test_drive_is_stored(self) -> None:
        drive = object()
        assert MinimalAdapter(drive).drive is drive


class TestExceptions:
    def test_hierarchy(self) -> None:
        for exc in (SourceUnavailable, ItemNotFound, Throttled, UploadNotSupported):
            assert issubclass(exc, SourceError)

    def test_throttled_carries_retry_after(self) -> None:
        exc = Throttled(12.5)
        assert exc.retry_after == 12.5
        assert "12.5" in str(exc)
        assert Throttled(message="slow down").retry_after is None


class TestDummyAdapterSpecifics:
    def test_offline_backend_raises_unavailable(self) -> None:
        backend = DummyBackend()
        backend.create("/a.pdf", b"a")
        adapter = DummyAdapter(DummyDrive(backend))
        batch = adapter.changes(None)
        backend.available = False
        with pytest.raises(SourceUnavailable):
            adapter.changes(batch.cursor)
        with pytest.raises(SourceUnavailable):
            adapter.exists(batch.events[0].item)
        with pytest.raises(SourceUnavailable):
            adapter.open_stream(batch.events[0].item)

    def test_upload_conflict_numbering(self, tmp_path: Path) -> None:
        backend = DummyBackend()
        adapter = DummyAdapter(DummyDrive(backend))
        file = tmp_path / "f"
        file.write_bytes(b"x")
        assert adapter.upload("/In", "doc.pdf", file).path == "/In/doc.pdf"
        assert adapter.upload("/In", "doc.pdf", file).path == "/In/doc (1).pdf"
        assert adapter.upload("/In", "doc.pdf", file).path == "/In/doc (2).pdf"
        assert adapter.upload("/In", "README", file).path == "/In/README"
        assert adapter.upload("/In", "README", file).path == "/In/README (1)"

    def test_backend_rejects_duplicate_create_and_missing(self) -> None:
        backend = DummyBackend()
        backend.create("/a.pdf", b"a")
        with pytest.raises(FileExistsError):
            backend.create("/A.PDF", b"b")
        with pytest.raises(FileNotFoundError):
            backend.delete("/nope.pdf")

    def test_create_then_delete_before_sync_reports_deleted(self) -> None:
        backend = DummyBackend()
        adapter = DummyAdapter(DummyDrive(backend))
        cursor = adapter.changes(None).cursor
        backend.create("/tmp.pdf", b"t")
        backend.delete("/tmp.pdf")
        batch = adapter.changes(cursor)
        assert [e.type for e in batch.events] == [
            ChangeType.DELETED,
            ChangeType.DELETED,
        ]
