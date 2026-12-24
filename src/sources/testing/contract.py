"""Contract test suite every source adapter must pass.

Usage in an adapter's tests::

    class TestMyAdapterContract(AdapterContract):
        @pytest.fixture
        def harness(self, tmp_path) -> AdapterHarness:
            return MyHarness(tmp_path)

The harness mutates the source the way a user would (outside paperless) and
gives access to the adapter under test. See ``_fork/ADAPTER.md``.
"""

from __future__ import annotations

import abc
import posixpath
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest

from sources import conf
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.adapters import Removal
from sources.adapters import RemovedTo
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.exceptions import FileChanged
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import PreviewNotSupported
from sources.exceptions import RestoreByHand
from sources.exceptions import UploadNotSupported

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

#: Method names an adapter must never have: the content of a file never changes.
FORBIDDEN_METHODS = (
    "write",
    "overwrite",
    "replace",
    "update_content",
)


class AdapterHarness(abc.ABC):
    """Drives one source for the contract tests."""

    adapter: SourceAdapter

    @abc.abstractmethod
    def create(self, path: str, content: bytes) -> None:
        """Create a file (and missing parent folders) outside paperless."""

    @abc.abstractmethod
    def modify(self, path: str, content: bytes) -> None: ...

    @abc.abstractmethod
    def move(self, old: str, new: str) -> None:
        """Move or rename a file (creating the target folder if needed)."""

    @abc.abstractmethod
    def delete(self, path: str) -> None: ...

    @abc.abstractmethod
    def snapshot(self) -> Any:
        """A comparable picture of the whole source (paths and contents)."""

    def set_mode(self, mode: str) -> None:
        self.adapter.drive.mode = mode

    def settle(self) -> None:
        """Wait until changes are observable (e.g. mtime granularity)."""


def drain(
    adapter: SourceAdapter,
    cursor: str | None,
    max_pages: int = 1000,
) -> tuple[list[ChangeEvent], str | None, bool]:
    """Call ``changes`` until ``has_more`` is false.

    Returns all events, the final cursor and whether any page was a reset.
    """
    events: list[ChangeEvent] = []
    reset = False
    for _ in range(max_pages):
        batch = adapter.changes(cursor)
        events.extend(batch.events)
        reset = reset or batch.reset
        cursor = batch.cursor
        if not batch.has_more:
            return events, cursor, reset
    msg = "adapter kept returning has_more"
    raise AssertionError(msg)


def _paths(events: list[ChangeEvent], kind: ChangeType | None = None) -> set[str]:
    return {e.item.path for e in events if kind is None or e.type is kind}


def _find(events: list[ChangeEvent], path: str) -> SourceItem:
    for event in events:
        if event.item.path == path:
            return event.item
    msg = f"{path} not in {sorted(_paths(events))}"
    raise AssertionError(msg)


class AdapterContract:
    """Shared tests. Subclasses provide a ``harness`` fixture."""

    @pytest.fixture(autouse=True)
    def _sources_tmp(self, settings: Settings, tmp_path: Path) -> None:
        settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"

    @pytest.fixture
    def harness(self) -> AdapterHarness:  # pragma: no cover - overridden
        raise NotImplementedError

    # --- helpers ---

    def _initial(self, harness: AdapterHarness) -> tuple[list[ChangeEvent], str | None]:
        events, cursor, reset = drain(harness.adapter, None)
        assert reset, "first run must be a reset (full listing)"
        return events, cursor

    def _next(
        self,
        harness: AdapterHarness,
        cursor: str | None,
    ) -> tuple[list[ChangeEvent], str | None]:
        harness.settle()
        events, cursor, reset = drain(harness.adapter, cursor)
        assert not reset, "an incremental run with a valid cursor must not reset"
        return events, cursor

    # --- interface ---

    def test_declares_type_key_and_capabilities(self, harness: AdapterHarness) -> None:
        adapter = harness.adapter
        assert isinstance(adapter, SourceAdapter)
        assert isinstance(type(adapter).type_key, str)
        assert type(adapter).type_key
        assert type(adapter).display_name

    def test_cannot_change_content(self, harness: AdapterHarness) -> None:
        for name in FORBIDDEN_METHODS:
            assert not hasattr(harness.adapter, name), name

    # --- changes ---

    def test_first_run_lists_all_files(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"a")
        harness.create("/Folder/b.pdf", b"bb")
        harness.create("/Folder/Sub/c.txt", b"ccc")
        events, _ = self._initial(harness)
        assert _paths(events) == {"/a.pdf", "/Folder/b.pdf", "/Folder/Sub/c.txt"}
        assert all(e.type is ChangeType.CREATED for e in events)
        assert _find(events, "/Folder/b.pdf").size == 2

    def test_full_listing_marks_resumed_pages(self, harness: AdapterHarness) -> None:
        """The core stores the cursor after every page. A full listing that
        continues from such a cursor must say so (``resumed``); otherwise the
        core would forget the files of the earlier pages and remove them."""
        for i in range(5):
            harness.create(f"/f{i}.pdf", b"x")
        batch = harness.adapter.changes(None)
        assert batch.reset
        assert not batch.resumed
        for _ in range(1000):
            if not batch.has_more:
                break
            batch = harness.adapter.changes(batch.cursor)
            if batch.reset:
                assert batch.resumed

    def test_first_run_of_empty_source(self, harness: AdapterHarness) -> None:
        events, cursor = self._initial(harness)
        assert events == []
        harness.create("/new.pdf", b"x")
        events, _ = self._next(harness, cursor)
        assert _paths(events, ChangeType.CREATED) == {"/new.pdf"}

    def test_reports_only_files_with_normalized_paths(
        self,
        harness: AdapterHarness,
    ) -> None:
        harness.create("/Deep/Er/file.pdf", b"x")
        events, _ = self._initial(harness)
        for event in events:
            path = event.item.path
            assert path.startswith("/")
            assert not path.endswith("/")
            assert "\\" not in path
            assert "//" not in path
        assert _paths(events) == {"/Deep/Er/file.pdf"}

    def test_no_changes_no_events(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"a")
        _, cursor = self._initial(harness)
        events, cursor = self._next(harness, cursor)
        assert events == []
        events, _ = self._next(harness, cursor)
        assert events == []

    def test_created(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"a")
        _, cursor = self._initial(harness)
        harness.create("/Folder/new.pdf", b"new")
        events, _ = self._next(harness, cursor)
        assert _paths(events, ChangeType.CREATED) == {"/Folder/new.pdf"}
        assert "/a.pdf" not in _paths(events)

    def test_modified_keeps_id(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"version 1")
        initial, cursor = self._initial(harness)
        before = _find(initial, "/a.pdf")
        harness.modify("/a.pdf", b"version 2 is longer")
        events, _ = self._next(harness, cursor)
        modified = [e for e in events if e.type is ChangeType.MODIFIED]
        assert [e.item.path for e in modified] == ["/a.pdf"]
        after = modified[0].item
        assert after.external_id == before.external_id
        assert (before.etag, before.ctag, before.sha256, before.size) != (
            after.etag,
            after.ctag,
            after.sha256,
            after.size,
        )

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            pytest.param("/In/a.pdf", "/Out/a.pdf", id="move"),
            pytest.param("/In/a.pdf", "/In/b.pdf", id="rename"),
            pytest.param("/In/a.pdf", "/Out/Deeper/b.pdf", id="move-and-rename"),
        ],
    )
    def test_moved(self, harness: AdapterHarness, old: str, new: str) -> None:
        harness.create(old, b"moving content")
        initial, cursor = self._initial(harness)
        before = _find(initial, old)
        harness.move(old, new)
        events, _ = self._next(harness, cursor)
        if harness.adapter.capabilities.stable_ids:
            assert len(events) == 1, events
            event = events[0]
            assert event.type is ChangeType.MOVED
            assert event.item.path == new
            assert event.old_path == old
            assert event.item.external_id == before.external_id
        else:
            moved = _paths(events, ChangeType.MOVED)
            created = _paths(events, ChangeType.CREATED)
            deleted = _paths(events, ChangeType.DELETED)
            assert moved == {new} or (created == {new} and deleted == {old})

    def test_deleted(self, harness: AdapterHarness) -> None:
        harness.create("/keep.pdf", b"keep")
        harness.create("/gone.pdf", b"gone")
        initial, cursor = self._initial(harness)
        gone = _find(initial, "/gone.pdf")
        harness.delete("/gone.pdf")
        events, _ = self._next(harness, cursor)
        assert [e.type for e in events] == [ChangeType.DELETED]
        assert events[0].item.external_id == gone.external_id

    def test_invalid_cursor_falls_back_to_full_listing(
        self,
        harness: AdapterHarness,
    ) -> None:
        harness.create("/a.pdf", b"a")
        events, _, reset = drain(harness.adapter, "this-is-not-a-valid-cursor")
        assert reset
        assert _paths(events) == {"/a.pdf"}

    def test_unicode_and_spaces_in_names(self, harness: AdapterHarness) -> None:
        name = "/Rechnungen 2024/Übersicht März (final) ñ.pdf"
        harness.create(name, b"u")
        events, _ = self._initial(harness)
        assert _paths(events) == {name}
        assert _find(events, name).name == posixpath.basename(name)

    # --- content ---

    def test_open_stream_returns_identical_bytes(self, harness: AdapterHarness) -> None:
        content = bytes(range(256)) * 50
        harness.create("/bin.pdf", content)
        events, _ = self._initial(harness)
        with harness.adapter.open_stream(_find(events, "/bin.pdf")) as stream:
            assert stream.read() == content

    def test_fetch_returns_identical_bytes_and_cleans_up(
        self,
        harness: AdapterHarness,
    ) -> None:
        content = b"%PDF-1.4 fake" * 100
        harness.create("/doc.pdf", content)
        events, _ = self._initial(harness)
        tmp_root = conf.tmp_dir()
        with harness.adapter.fetch(_find(events, "/doc.pdf")) as path:
            assert Path(path).read_bytes() == content
            fetched = Path(path)
        if tmp_root in fetched.parents:
            assert not fetched.exists(), "temporary copy must be removed"
        else:
            assert fetched.read_bytes() == content, "original must be untouched"

    def test_fetch_cleans_up_on_exception(self, harness: AdapterHarness) -> None:
        harness.create("/doc.pdf", b"content")
        events, _ = self._initial(harness)
        tmp_root = conf.tmp_dir()
        fetched: Path | None = None
        with (
            pytest.raises(RuntimeError, match="boom"),
            harness.adapter.fetch(_find(events, "/doc.pdf")) as path,
        ):
            fetched = Path(path)
            raise RuntimeError("boom")
        assert fetched is not None
        if tmp_root in fetched.parents:
            assert not fetched.exists()
        else:
            assert fetched.read_bytes() == b"content"

    def test_exists(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"a")
        events, _ = self._initial(harness)
        item = _find(events, "/a.pdf")
        assert harness.adapter.exists(item)
        harness.delete("/a.pdf")
        harness.settle()
        assert not harness.adapter.exists(item)

    def test_reading_missing_item_raises(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"a")
        events, _ = self._initial(harness)
        item = _find(events, "/a.pdf")
        harness.delete("/a.pdf")
        harness.settle()
        with pytest.raises(ItemNotFound):
            harness.adapter.open_stream(item).close()
        with pytest.raises(ItemNotFound), harness.adapter.fetch(item):
            pass  # pragma: no cover

    def test_reading_never_changes_the_source(self, harness: AdapterHarness) -> None:
        harness.create("/a.pdf", b"a")
        harness.create("/F/b.pdf", b"b")
        before = harness.snapshot()
        events, cursor = self._initial(harness)
        for event in events:
            assert harness.adapter.exists(event.item)
            with harness.adapter.open_stream(event.item) as stream:
                stream.read()
            with harness.adapter.fetch(event.item) as path:
                Path(path).read_bytes()
        self._next(harness, cursor)
        assert harness.snapshot() == before

    # --- preview (list_paths) ---

    @staticmethod
    def _state_files() -> set[tuple[str, int]]:
        base = conf.state_dir()
        if not base.exists():
            return set()
        return {
            (p.as_posix(), p.stat().st_mtime_ns) for p in base.rglob("*") if p.is_file()
        }

    def test_list_paths_unsupported_raises(self, harness: AdapterHarness) -> None:
        if harness.adapter.capabilities.preview:
            pytest.skip("adapter supports preview")
        with pytest.raises(PreviewNotSupported):
            list(harness.adapter.list_paths())

    def test_list_paths_matches_full_listing(self, harness: AdapterHarness) -> None:
        if not harness.adapter.capabilities.preview:
            pytest.skip("adapter does not support preview")
        harness.create("/a.pdf", b"a")
        harness.create("/F/b.pdf", b"b")
        harness.create("/F/G/c d.pdf", b"c")
        listed = list(harness.adapter.list_paths())
        assert len(listed) == len(set(listed))
        for path in listed:
            assert path.startswith("/")
            assert posixpath.normpath(path) == path
        events, _ = self._initial(harness)
        assert set(listed) == _paths(events)

    def test_list_paths_limit(self, harness: AdapterHarness) -> None:
        if not harness.adapter.capabilities.preview:
            pytest.skip("adapter does not support preview")
        for i in range(5):
            harness.create(f"/f{i}.pdf", b"x")
        assert len(list(harness.adapter.list_paths(limit=3))) == 3
        assert len(list(harness.adapter.list_paths(limit=10))) == 5

    def test_list_paths_has_no_side_effects(self, harness: AdapterHarness) -> None:
        if not harness.adapter.capabilities.preview:
            pytest.skip("adapter does not support preview")
        harness.create("/a.pdf", b"a")
        _, cursor = self._initial(harness)
        harness.create("/new.pdf", b"n")
        harness.settle()
        source_before = harness.snapshot()
        state_before = self._state_files()
        assert "/new.pdf" in set(harness.adapter.list_paths())
        assert harness.snapshot() == source_before
        assert self._state_files() == state_before
        # the stored cursor still sees the new file: list_paths kept no state
        events, _ = self._next(harness, cursor)
        assert _paths(events, ChangeType.CREATED) == {"/new.pdf"}

    # --- upload ---

    def test_upload_creates_new_file_never_overwrites(
        self,
        harness: AdapterHarness,
        tmp_path: Path,
    ) -> None:
        adapter = harness.adapter
        upload = tmp_path / "upload.pdf"
        upload.write_bytes(b"uploaded")
        if not adapter.capabilities.upload:
            with pytest.raises(UploadNotSupported):
                adapter.upload("/Inbox", "upload.pdf", upload)
            return
        harness.create("/Inbox/upload.pdf", b"existing")
        before = harness.snapshot()
        if adapter.capabilities.renames_uploads:
            item = adapter.upload("/Inbox", "upload.pdf", upload)
            assert item.path != "/Inbox/upload.pdf"
        else:
            with pytest.raises(NameTaken):
                adapter.upload("/Inbox", "upload.pdf", upload)
            assert harness.snapshot() == before
            item = adapter.upload("/Inbox", "upload (PPL-1).pdf", upload)
            assert item.path == "/Inbox/upload (PPL-1).pdf"
        assert item.path.startswith("/Inbox/")
        with adapter.open_stream(item) as stream:
            assert stream.read() == b"uploaded"
        after = harness.snapshot()
        # everything that existed before is unchanged
        if isinstance(before, dict):
            for key, value in before.items():
                assert after[key] == value

    # --- move and delete (#191) ---

    @pytest.fixture
    def movable(self, harness: AdapterHarness) -> AdapterHarness:
        if not harness.adapter.capabilities.move:
            pytest.skip("adapter does not move files")
        harness.set_mode("move_rename")
        return harness

    def _stat(self, harness: AdapterHarness, path: str) -> SourceItem:
        item = harness.adapter.stat_path(path)
        assert item is not None
        return item

    @pytest.mark.parametrize("mode", ["read_only", "upload_only"])
    def test_lower_modes_change_nothing(
        self,
        movable: AdapterHarness,
        mode: str,
    ) -> None:
        movable.create("/A/a.pdf", b"a")
        before = movable.snapshot()
        item = self._stat(movable, "/A/a.pdf")
        movable.set_mode(mode)
        with pytest.raises(OperationRefused):
            movable.adapter.move(item, "/B", "b.pdf")
        for reason in Removal:
            with pytest.raises(OperationRefused):
                movable.adapter.delete(item, reason=reason)
        assert movable.snapshot() == before

    def test_deleting_documents_needs_its_mode(self, movable: AdapterHarness) -> None:
        movable.create("/A/a.pdf", b"a")
        before = movable.snapshot()
        item = self._stat(movable, "/A/a.pdf")
        with pytest.raises(OperationRefused):
            movable.adapter.delete(item, reason=Removal.DOCUMENT)
        assert movable.snapshot() == before

    def test_delete_and_restore(self, movable: AdapterHarness) -> None:
        """A removed file comes back with its content, or only by hand."""
        adapter = movable.adapter
        if not adapter.capabilities.delete:
            pytest.skip("adapter does not delete files of documents")
        movable.set_mode("move_rename_delete")
        movable.create("/A/a.pdf", b"deleted content")
        movable.create("/A/b.pdf", b"b")
        events, cursor = self._initial(movable)
        item = adapter.stat(_find(events, "/A/a.pdf"))
        removed = adapter.delete(item, reason=Removal.DOCUMENT)
        assert removed.place == adapter.removes_to
        assert adapter.stat_path("/A/a.pdf") is None
        assert adapter.find_removed(item).place == removed.place
        if removed.place == RemovedTo.GONE:
            with pytest.raises((RestoreByHand, ItemNotFound)):
                adapter.restore(removed, "/A", "a.pdf")
            return
        with pytest.raises((NameTaken, RestoreByHand)):
            adapter.restore(removed, "/A", "b.pdf")
        try:
            restored = adapter.restore(removed, "/New", "c.pdf")
        except RestoreByHand:
            return
        assert restored.path == "/New/c.pdf"
        with adapter.open_stream(restored) as stream:
            assert stream.read() == b"deleted content"
        if adapter.capabilities.stable_ids:
            assert restored.external_id == item.external_id
        events, _ = self._next(movable, cursor)
        assert "/New/c.pdf" in _paths(events)
        with pytest.raises(ItemNotFound):
            adapter.restore(removed, "/A", "a.pdf")

    def test_read_only_refuses_uploads(
        self,
        harness: AdapterHarness,
        tmp_path: Path,
    ) -> None:
        harness.set_mode("read_only")
        upload = tmp_path / "upload.pdf"
        upload.write_bytes(b"uploaded")
        before = harness.snapshot()
        with pytest.raises(UploadNotSupported):
            harness.adapter.upload("/", "upload.pdf", upload)
        assert harness.snapshot() == before

    @pytest.mark.parametrize(
        ("folder", "name"),
        [
            pytest.param("/In", "b.pdf", id="rename"),
            pytest.param("/In", "A.pdf", id="case"),
            pytest.param("/Out/Deeper", "a.pdf", id="move-to-new-folder"),
            pytest.param("/", "Übersicht (1).pdf", id="move-to-root"),
        ],
    )
    def test_move(self, movable: AdapterHarness, folder: str, name: str) -> None:
        movable.create("/In/a.pdf", b"moving content")
        movable.create("/In/other.pdf", b"other")
        events, cursor = self._initial(movable)
        before = _find(events, "/In/a.pdf")
        current = movable.adapter.stat(before)
        assert (current.external_id, current.path) == (before.external_id, before.path)
        target = posixpath.join(folder, name)
        moved = movable.adapter.move(current, folder, name)
        assert moved.path == target
        with movable.adapter.open_stream(moved) as stream:
            assert stream.read() == b"moving content"
        # The next sync reports it as the same file and nothing else.
        events, _ = self._next(movable, cursor)
        assert _paths(events) == {target}
        if movable.adapter.capabilities.stable_ids:
            assert moved.external_id == before.external_id
            assert [e.type for e in events] == [ChangeType.MOVED]
            assert events[0].item.external_id == before.external_id

    def test_move_never_replaces(self, movable: AdapterHarness) -> None:
        movable.create("/A/a.pdf", b"a")
        movable.create("/B/taken.pdf", b"b")
        before = movable.snapshot()
        item = self._stat(movable, "/A/a.pdf")
        with pytest.raises(NameTaken):
            movable.adapter.move(item, "/B", "taken.pdf")
        assert movable.snapshot() == before

    def test_changed_file_is_neither_moved_nor_deleted(
        self,
        movable: AdapterHarness,
    ) -> None:
        movable.create("/A/a.pdf", b"a")
        item = self._stat(movable, "/A/a.pdf")
        movable.settle()
        movable.modify("/A/a.pdf", b"changed since")
        before = movable.snapshot()
        with pytest.raises(FileChanged):
            movable.adapter.move(item, "/B", "a.pdf")
        with pytest.raises(FileChanged):
            movable.adapter.delete(item)
        assert movable.snapshot() == before

    def test_missing_file(self, movable: AdapterHarness) -> None:
        movable.create("/A/a.pdf", b"a")
        item = self._stat(movable, "/A/a.pdf")
        movable.delete("/A/a.pdf")
        movable.settle()
        with pytest.raises(ItemNotFound):
            movable.adapter.stat(item)
        with pytest.raises(ItemNotFound):
            movable.adapter.move(item, "/B", "a.pdf")
        with pytest.raises(ItemNotFound):
            movable.adapter.delete(item)
        assert movable.adapter.stat_path("/A/a.pdf") is None

    def test_delete(self, movable: AdapterHarness) -> None:
        movable.create("/A/a.pdf", b"a")
        movable.create("/A/b.pdf", b"b")
        events, cursor = self._initial(movable)
        movable.adapter.delete(movable.adapter.stat(_find(events, "/A/a.pdf")))
        events, _ = self._next(movable, cursor)
        assert [(e.type, e.item.path) for e in events] == [
            (ChangeType.DELETED, "/A/a.pdf"),
        ]

    def test_discard_upload(self, harness: AdapterHarness, tmp_path: Path) -> None:
        """Only a new file that nobody changed, in every mode with uploads."""
        adapter = harness.adapter
        if (
            type(adapter).discard_upload is SourceAdapter.discard_upload
            or not adapter.capabilities.move
        ):
            pytest.skip("adapter does not take uploads back")
        upload = tmp_path / "upload.pdf"
        upload.write_bytes(b"uploaded")
        harness.create("/A/a.pdf", b"a")
        before = harness.snapshot()
        adapter.discard_upload(adapter.upload("/A", "upload.pdf", upload))
        assert harness.snapshot() == before
        item = adapter.upload("/A", "upload.pdf", upload)
        harness.settle()
        harness.modify("/A/upload.pdf", b"changed since")
        before = harness.snapshot()
        with pytest.raises(FileChanged):
            adapter.discard_upload(item)
        harness.set_mode("read_only")
        with pytest.raises(OperationRefused):
            adapter.discard_upload(item)
        assert harness.snapshot() == before

    def test_list_folder(self, movable: AdapterHarness) -> None:
        movable.create("/A/a.pdf", b"aa")
        movable.create("/A/Sub/b.pdf", b"b")
        listed = movable.adapter.list_folder("/A")
        assert [(item.path, item.size) for item in listed] == [("/A/a.pdf", 2)]
        assert movable.adapter.list_folder("/Missing") == []

    @pytest.mark.parametrize("name", ["", "..", "a/b.pdf", "a\\b.pdf"])
    def test_move_refuses_invalid_names(
        self,
        movable: AdapterHarness,
        name: str,
    ) -> None:
        movable.create("/A/a.pdf", b"a")
        item = self._stat(movable, "/A/a.pdf")
        with pytest.raises(ValueError, match="Invalid file name"):
            movable.adapter.move(item, "/B", name)
