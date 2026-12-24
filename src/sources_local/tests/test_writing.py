"""Creating and moving files in a local folder never replaces one (#191)."""

from __future__ import annotations

import errno
import os
from typing import TYPE_CHECKING

import pytest

from sources.adapters import Removal
from sources.adapters import RemovedFile
from sources.adapters import RemovedTo
from sources.exceptions import FileLocked
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import SourceUnavailable
from sources_local import writing
from sources_local.adapter import TEMP_MAX_AGE
from sources_local.adapter import LocalFolderAdapter
from sources_local.tests.conftest import FakeDrive
from sources_local.writing import rename_no_replace

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture


@pytest.fixture
def adapter(root: Path) -> LocalFolderAdapter:
    return LocalFolderAdapter(FakeDrive(str(root), mode="move_rename"))


@pytest.fixture
def file(tmp_path: Path) -> Path:
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"new scan")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path


def unsupported(code: int = errno.EINVAL):
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(code, os.strerror(code))

    return fail


@pytest.fixture(params=["renameat2", "link", "placeholder"])
def method(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Every way of renaming, as if the file system did not know the others."""
    if request.param != "renameat2":
        monkeypatch.setattr(writing, "_renameat2", unsupported())
    if request.param == "placeholder":
        monkeypatch.setattr(writing, "_link_and_unlink", unsupported(errno.EPERM))
    return request.param


class TestRename:
    def test_renames(self, root: Path, method: str) -> None:
        (root / "a").write_bytes(b"a")
        rename_no_replace(root / "a", root / "b")
        assert [p.name for p in root.iterdir()] == ["b"]
        assert (root / "b").read_bytes() == b"a"

    def test_never_replaces(self, root: Path, method: str) -> None:
        (root / "a").write_bytes(b"a")
        (root / "b").write_bytes(b"b")
        with pytest.raises(FileExistsError):
            rename_no_replace(root / "a", root / "b")
        assert (root / "a").read_bytes() == b"a"
        assert (root / "b").read_bytes() == b"b"

    def test_missing_file_leaves_nothing_behind(self, root: Path, method: str) -> None:
        with pytest.raises(FileNotFoundError):
            rename_no_replace(root / "a", root / "b")
        assert list(root.iterdir()) == []

    def test_placeholder_that_somebody_filled_is_kept(
        self,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (root / "a").write_bytes(b"a")
        close = os.close

        def fill(handle: int) -> None:
            os.write(handle, b"somebody else")
            close(handle)

        monkeypatch.setattr(os, "close", fill)
        with pytest.raises(FileExistsError):
            writing._reserve_and_replace(root / "a", root / "b")
        monkeypatch.undo()
        assert (root / "a").read_bytes() == b"a"
        assert (root / "b").read_bytes() == b"somebody else"

    def test_finishes_an_interrupted_rename(self, root: Path) -> None:
        """Between linking the new name and removing the old one."""
        (root / "a").write_bytes(b"a")
        (root / "b").hardlink_to(root / "a")
        rename_no_replace(root / "a", root / "b")
        assert [p.name for p in root.iterdir()] == ["b"]

    def test_case_only(
        self,
        root: Path,
        method: str,
        mocker: MockerFixture,
    ) -> None:
        """A case-insensitive file system finds the file under both names."""
        (root / "a").write_bytes(b"a")
        mocker.patch.object(writing, "_same_file", return_value=True)
        rename_no_replace(root / "a", root / "A")
        assert [p.name for p in root.iterdir()] == ["A"]


class TestMove:
    def test_keeps_the_modification_time(self, adapter, root: Path) -> None:
        (root / "a.pdf").write_bytes(b"a")
        os.utime(root / "a.pdf", (1_600_000_000, 1_600_000_000))
        moved = adapter.move(adapter.stat_path("/a.pdf"), "/B/C", "b.pdf")
        assert moved.modified.timestamp() == 1_600_000_000
        assert (root / "B/C/b.pdf").stat().st_mtime == 1_600_000_000

    def test_new_folders_are_removed_on_failure(
        self,
        adapter,
        root: Path,
        mocker: MockerFixture,
    ) -> None:
        (root / "a.pdf").write_bytes(b"a")
        (root / "Old").mkdir()
        item = adapter.stat_path("/a.pdf")
        mocker.patch(
            "sources_local.adapter.rename_no_replace",
            side_effect=OSError(errno.EIO, "I/O error"),
        )
        with pytest.raises(SourceUnavailable, match="I/O error"):
            adapter.move(item, "/Old/New/Deeper", "a.pdf")
        assert sorted(p.name for p in root.rglob("*")) == ["Old", "a.pdf"]

    @pytest.mark.parametrize(
        ("code", "error"),
        [
            (errno.EXDEV, OperationRefused),
            (errno.EACCES, OperationRefused),
            (errno.ENAMETOOLONG, OperationRefused),
            (errno.EBUSY, FileLocked),
            (errno.ENOSPC, SourceUnavailable),
        ],
    )
    def test_errors(
        self,
        adapter,
        root: Path,
        mocker: MockerFixture,
        code: int,
        error: type[Exception],
    ) -> None:
        (root / "a.pdf").write_bytes(b"a")
        item = adapter.stat_path("/a.pdf")
        mocker.patch(
            "sources_local.adapter.rename_no_replace",
            side_effect=OSError(code, os.strerror(code)),
        )
        with pytest.raises(error):
            adapter.move(item, "/B", "a.pdf")
        assert [p.name for p in root.iterdir()] == ["a.pdf"]

    def test_target_behind_a_link_is_refused(
        self,
        adapter,
        root: Path,
        tmp_path: Path,
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "Link").symlink_to(outside)
        (root / "a.pdf").write_bytes(b"a")
        with pytest.raises(OperationRefused, match="symbolic link"):
            adapter.move(adapter.stat_path("/a.pdf"), "/Link/New", "a.pdf")
        assert list(outside.iterdir()) == []

    def test_file_in_the_place_of_the_folder(self, adapter, root: Path) -> None:
        (root / "a.pdf").write_bytes(b"a")
        (root / "B").write_bytes(b"not a folder")
        with pytest.raises(OperationRefused, match="in the place of the folder"):
            adapter.move(adapter.stat_path("/a.pdf"), "/B/C", "a.pdf")

    def test_link_with_the_name_is_not_replaced(self, adapter, root: Path) -> None:
        (root / "a.pdf").write_bytes(b"a")
        (root / "b.pdf").symlink_to(root / "nowhere")
        with pytest.raises(NameTaken):
            adapter.move(adapter.stat_path("/a.pdf"), "/", "b.pdf")
        assert (root / "b.pdf").is_symlink()


class TestUpload:
    def test_upload(self, adapter, root: Path, file: Path) -> None:
        item = adapter.upload("/Scans/2026", "scan.pdf", file)
        stored = root / "Scans/2026/scan.pdf"
        assert stored.read_bytes() == b"new scan"
        assert stored.stat().st_mtime == 1_700_000_000
        assert [p.name for p in stored.parent.iterdir()] == ["scan.pdf"]
        # The sync knows it under the same ID.
        (event,) = adapter.changes(None).events
        assert event.item.external_id == item.external_id
        assert event.item.sha256 == item.sha256

    def test_failure_leaves_nothing_behind(
        self,
        adapter,
        root: Path,
        file: Path,
        mocker: MockerFixture,
    ) -> None:
        mocker.patch(
            "sources_local.adapter.compute_checksum",
            side_effect=["one", "two"],
        )
        with pytest.raises(SourceUnavailable, match="not identical"):
            adapter.upload("/Scans", "scan.pdf", file)
        assert list(root.iterdir()) == []

    def test_name_taken_while_copying(
        self,
        adapter,
        root: Path,
        file: Path,
        mocker: MockerFixture,
    ) -> None:
        def fsync(handle: int) -> None:
            (root / "scan.pdf").write_bytes(b"somebody else's")

        mocker.patch("sources_local.adapter.os.fsync", side_effect=fsync)
        with pytest.raises(NameTaken):
            adapter.upload("/", "scan.pdf", file)
        assert [p.name for p in root.iterdir()] == ["scan.pdf"]
        assert (root / "scan.pdf").read_bytes() == b"somebody else's"

    def test_leftovers_of_a_crash_are_removed(
        self,
        adapter,
        root: Path,
        file: Path,
        mocker: MockerFixture,
    ) -> None:
        leftover = root / f".paperless-{'0' * 32}.tmp"
        leftover.write_bytes(b"half")
        other = root / ".paperless-notes.tmp"
        other.write_bytes(b"the user's own")
        adapter.upload("/", "one.pdf", file)
        assert leftover.exists()  # may belong to a running upload
        now = leftover.stat().st_ctime
        mocker.patch(
            "sources_local.adapter.time.time",
            return_value=now + TEMP_MAX_AGE + 1,
        )
        adapter.upload("/", "two.pdf", file)
        assert not leftover.exists()
        assert other.exists()


class TestTrashFolder:
    @pytest.fixture
    def adapter(self, root: Path) -> LocalFolderAdapter:
        drive = FakeDrive(
            str(root),
            mode="move_rename_delete",
            trash_folder="/.paperless-trash",
        )
        (root / "a.pdf").write_bytes(b"a")
        return LocalFolderAdapter(drive)

    @pytest.fixture
    def other_file_system(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The trash folder is a mount of its own."""
        rename = rename_no_replace

        def fail(source: Path, target: Path) -> None:
            if (".paperless-trash" in str(source)) != (
                ".paperless-trash" in str(target)
            ):
                raise OSError(errno.EXDEV, "cross-device")
            rename(source, target)

        monkeypatch.setattr("sources_local.adapter.rename_no_replace", fail)

    def names(self, root: Path) -> list[str]:
        return sorted(
            p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
        )

    def test_completing_a_move_leaves_nothing(
        self,
        adapter: LocalFolderAdapter,
        root: Path,
    ) -> None:
        removed = adapter.delete(adapter.stat_path("/a.pdf"))
        assert removed.place == "gone"
        assert self.names(root) == []

    def test_identical_file(self, adapter: LocalFolderAdapter, root: Path) -> None:
        adapter.drive.mode = "move_rename"
        item = adapter.stat_path("/a.pdf")
        removed = adapter.delete(item, reason=Removal.IDENTICAL)
        assert removed.path == "/.paperless-trash/a.pdf"
        with pytest.raises(OperationRefused):
            adapter.purge(removed)
        assert self.names(root) == [".paperless-trash/a.pdf"]

    @pytest.mark.usefixtures("other_file_system")
    def test_other_file_system(self, adapter: LocalFolderAdapter, root: Path) -> None:
        item = adapter.stat_path("/a.pdf")
        removed = adapter.delete(item, reason=Removal.DOCUMENT)
        assert self.names(root) == [".paperless-trash/a.pdf"]
        restored = adapter.restore(removed, "/New", "a.pdf")
        assert restored.path == "/New/a.pdf"
        assert self.names(root) == ["New/a.pdf"]

    @pytest.mark.usefixtures("other_file_system")
    def test_interrupted_copy_is_used(
        self,
        adapter: LocalFolderAdapter,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        item = adapter.stat_path("/a.pdf")
        with monkeypatch.context() as patch:
            patch.setattr(adapter, "_remove", unsupported())
            with pytest.raises(OSError, match="Invalid"):
                adapter.delete(item, reason=Removal.DOCUMENT)
        assert self.names(root) == [".paperless-trash/a.pdf", "a.pdf"]
        adapter.delete(item, reason=Removal.DOCUMENT)
        assert self.names(root) == [".paperless-trash/a.pdf"]

    def test_purge(self, adapter: LocalFolderAdapter, root: Path) -> None:
        item = adapter.stat_path("/a.pdf")
        removed = adapter.delete(item, reason=Removal.DOCUMENT)
        adapter.purge(removed)
        assert self.names(root) == []
        adapter.purge(removed)  # gone already

    def test_purge_only_the_known_file(
        self,
        adapter: LocalFolderAdapter,
        root: Path,
    ) -> None:
        (root / "b.pdf").write_bytes(b"b")
        adapter.purge(RemovedFile(place=RemovedTo.TRASH_FOLDER, path="/b.pdf"))
        adapter.purge(RemovedFile(place=RemovedTo.TRASH_FOLDER, path="/../x"))
        adapter.purge(RemovedFile())
        assert self.names(root) == ["a.pdf", "b.pdf"]
