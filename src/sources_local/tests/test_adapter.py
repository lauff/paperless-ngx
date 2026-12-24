"""Local folder adapter specifics beyond the contract suite."""

from __future__ import annotations

import builtins
import contextlib
import gzip
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from sources import conf
from sources.adapters import ChangeType
from sources.adapters import SourceItem
from sources.exceptions import ItemNotFound
from sources.exceptions import OperationRefused
from sources.exceptions import SourceUnavailable
from sources.hashing import hash_file
from sources.pathrules import InvalidRule
from sources.pathrules import normalize
from sources.registry import registry
from sources.testing.contract import drain
from sources.testing.factories import SourceDriveFactory
from sources_local import adapter as adapter_module
from sources_local.adapter import LocalFolderAdapter
from sources_local.snapshot import KEEP
from sources_local.snapshot import Entry
from sources_local.snapshot import SnapshotStore
from sources_local.tests.conftest import FakeDrive

if TYPE_CHECKING:
    from collections.abc import Iterator


def write(root: Path, rel: str, content: bytes) -> Path:
    path = root / rel.lstrip("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def by_path(events):
    return {e.item.path: e for e in events}


@pytest.fixture
def adapter(root: Path) -> LocalFolderAdapter:
    return LocalFolderAdapter(FakeDrive(str(root)))


class TestRegistration:
    def test_registered_as_local(self) -> None:
        assert registry.get("local") is LocalFolderAdapter

    @pytest.mark.django_db
    def test_drive_get_adapter(self, root: Path) -> None:
        drive = SourceDriveFactory(
            account__adapter_type="local",
            external_id=str(root),
            root_path="/Sub",
        )
        adapter = drive.get_adapter()
        assert isinstance(adapter, LocalFolderAdapter)
        assert adapter.root == root / "Sub"


class TestItems:
    def test_item_metadata_and_hashes(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/Scans/scan.pdf", b"%PDF-1.4 scan")
        batch = adapter.changes(None)
        item = batch.events[0].item
        sha, qxh, size = hash_file(f)
        st = f.stat()
        assert item.path == "/Scans/scan.pdf"
        assert item.name == "scan.pdf"
        assert item.size == size
        assert item.sha256 == sha
        assert item.source_hash == qxh
        assert item.mime_type == "application/pdf"
        assert item.external_id == f"{st.st_dev}:{st.st_ino}"
        assert item.modified is not None
        assert int(item.modified.timestamp()) == int(st.st_mtime)

    def test_identical_files_share_hashes(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        write(root, "/a/copy1.pdf", b"same")
        write(root, "/b/copy2.pdf", b"same")
        events = adapter.changes(None).events
        a, b = (e.item for e in events)
        assert a.sha256 == b.sha256
        assert a.source_hash == b.source_hash
        assert a.external_id != b.external_id


class TestChangeDetection:
    def test_safe_save_replacement_keeps_id(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/doc.pdf", b"v1")
        first = adapter.changes(None)
        old_id = first.events[0].item.external_id
        tmp = write(root, "/.doc.pdf.tmp", b"version two")
        tmp.replace(f)  # new inode at the same path
        batch = adapter.changes(first.cursor)
        assert [(e.type, e.item.path, e.item.external_id) for e in batch.events] == [
            (ChangeType.MODIFIED, "/doc.pdf", old_id),
        ]

    def test_replacement_with_same_content_is_silent(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/doc.pdf", b"same content")
        first = adapter.changes(None)
        tmp = write(root, "/x.tmp", b"same content")
        tmp.replace(f)
        assert adapter.changes(first.cursor).events == []

    def test_touch_without_content_change_is_silent(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/doc.pdf", b"content")
        first = adapter.changes(None)
        os.utime(f, ns=(f.stat().st_atime_ns, f.stat().st_mtime_ns + 5_000_000_000))
        assert adapter.changes(first.cursor).events == []

    def test_copy_and_delete_move_detected_by_checksum(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/old/doc.pdf", b"moved by copy")
        first = adapter.changes(None)
        old_id = first.events[0].item.external_id
        target = root / "new" / "doc.pdf"
        target.parent.mkdir()
        shutil.copyfile(f, target)  # new inode
        f.unlink()
        batch = adapter.changes(first.cursor)
        assert len(batch.events) == 1
        event = batch.events[0]
        assert event.type is ChangeType.MOVED
        assert event.old_path == "/old/doc.pdf"
        assert event.item.path == "/new/doc.pdf"
        assert event.item.external_id == old_id

    def test_moving_identical_files_together(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        write(root, "/a/1.pdf", b"dup")
        write(root, "/a/2.pdf", b"dup")
        first = adapter.changes(None)
        ids = {e.item.external_id for e in first.events}
        (root / "a").rename(root / "b")
        batch = adapter.changes(first.cursor)
        assert {e.type for e in batch.events} == {ChangeType.MOVED}
        assert {e.item.path for e in batch.events} == {"/b/1.pdf", "/b/2.pdf"}
        assert {e.item.external_id for e in batch.events} == ids

    def test_folder_rename_moves_all_files(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        for i in range(5):
            write(root, f"/Old/Sub/f{i}.pdf", f"file {i}".encode())
        first = adapter.changes(None)
        (root / "Old").rename(root / "New")
        batch = adapter.changes(first.cursor)
        assert len(batch.events) == 5
        assert all(e.type is ChangeType.MOVED for e in batch.events)
        assert all(e.old_path.startswith("/Old/Sub/") for e in batch.events)

    def test_inode_reuse_is_not_a_move(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/new.pdf", b"brand new content")
        st = f.stat()
        # previous run knew a different file at another path with this inode
        token = adapter.store.save(
            {
                "/deleted.pdf": Entry(
                    "old-id",
                    st.st_dev,
                    st.st_ino,
                    3,
                    1,
                    "ab" * 32,
                    "q",
                ),
            },
        )
        batch = adapter.changes(token)
        types = {e.item.path: e.type for e in batch.events}
        assert types == {
            "/new.pdf": ChangeType.CREATED,
            "/deleted.pdf": ChangeType.DELETED,
        }
        created = next(e for e in batch.events if e.type is ChangeType.CREATED)
        assert created.item.external_id != "old-id"

    def test_new_id_avoids_collision_with_known_id(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/new.pdf", b"other content")
        st = f.stat()
        token = adapter.store.save(
            {
                "/kept.pdf": Entry(
                    f"{st.st_dev}:{st.st_ino}",
                    0,
                    0,
                    1,
                    1,
                    "cd" * 32,
                    "q",
                ),
            },
        )
        write(root, "/kept.pdf", b"x")  # different inode, path match keeps its id
        batch = adapter.changes(token)
        ids = [e.item.external_id for e in batch.events if e.item.path == "/new.pdf"]
        assert ids == [f"{st.st_dev}:{st.st_ino}#2"]

    def test_unchanged_files_are_not_rehashed(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
        monkeypatch,
    ) -> None:
        for i in range(10):
            write(root, f"/f{i}.pdf", f"{i}".encode())
        first = adapter.changes(None)
        calls: list[Path] = []
        original = adapter_module.hash_file

        def counting(path: Path):
            calls.append(path)
            return original(path)

        monkeypatch.setattr(adapter_module, "hash_file", counting)
        write(root, "/f3.pdf", b"changed!")
        adapter.changes(first.cursor)
        assert [p.name for p in calls] == ["f3.pdf"]

    def test_vanishing_file_during_scan_is_skipped(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
        monkeypatch,
    ) -> None:
        write(root, "/a.pdf", b"a")
        write(root, "/b.pdf", b"b")

        def flaky(path: Path):
            if path.name == "b.pdf":
                raise FileNotFoundError(path)
            return hash_file(path)

        monkeypatch.setattr(adapter_module, "hash_file", flaky)
        batch = adapter.changes(None)
        assert {e.item.path for e in batch.events} == {"/a.pdf"}

    def test_old_cursor_still_works(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        write(root, "/a.pdf", b"a")
        first = adapter.changes(None)
        write(root, "/b.pdf", b"b")
        adapter.changes(first.cursor)  # cursor of this run is "lost"
        write(root, "/c.pdf", b"c")
        events, _, reset = drain(adapter, first.cursor)
        assert not reset
        assert {e.item.path for e in events} == {"/b.pdf", "/c.pdf"}

    def test_corrupt_snapshot_means_reset(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        write(root, "/a.pdf", b"a")
        first = adapter.changes(None)
        snap = adapter.store.dir / f"{first.cursor}.json.gz"
        snap.write_bytes(b"not gzip")
        batch = adapter.changes(first.cursor)
        assert batch.reset
        assert [e.type for e in batch.events] == [ChangeType.CREATED]

    def test_state_lives_outside_the_folder(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        write(root, "/a.pdf", b"a")
        adapter.changes(None)
        assert conf.state_dir() in adapter.store.dir.parents
        assert sorted(p.name for p in root.rglob("*")) == ["a.pdf"]


class TestSnapshotStore:
    def test_keeps_only_last_snapshots(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path, "/root")
        tokens = [store.save({}) for _ in range(KEEP + 3)]
        remaining = set(store.tokens())
        assert len(remaining) == KEEP
        assert tokens[-1] in remaining

    def test_new_snapshot_kept_with_equal_timestamps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Coarse file system timestamps (e.g. in containers) must not make
        pruning keep too many snapshots or drop the new one."""
        store = SnapshotStore(tmp_path, "/root")
        for _ in range(KEEP + 2):
            token = store.save({})
            for f in store.dir.glob("*.json.gz"):
                os.utime(f, ns=(1, 1))
            remaining = set(store.tokens())
            assert token in remaining
            assert len(remaining) <= KEEP

    @pytest.mark.parametrize(
        "token",
        [None, "", "../../etc/passwd", "zz", "0123456789abcdef0123456789abcdef"],
    )
    def test_invalid_tokens(self, tmp_path: Path, token: str | None) -> None:
        assert SnapshotStore(tmp_path, "/root").load(token) is None

    def test_roundtrip(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path, "/root")
        entries = {"/ä.pdf": Entry("1:2", 1, 2, 3, 4, "s", "q")}
        assert store.load(store.save(entries)) == entries
        with gzip.open(next(store.dir.glob("*.json.gz")), "rt") as f:
            assert "1:2" in f.read()

    def test_different_roots_use_different_dirs(self, tmp_path: Path) -> None:
        assert SnapshotStore(tmp_path, "/a").dir != SnapshotStore(tmp_path, "/b").dir

    def test_no_tokens_without_dir(self, tmp_path: Path) -> None:
        assert SnapshotStore(tmp_path, "/never").tokens() == []


class TestSafety:
    def test_symlinks_are_not_followed(
        self,
        root: Path,
        tmp_path: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        write(outside, "/secret.pdf", b"secret")
        write(root, "/real.pdf", b"real")
        (root / "link-dir").symlink_to(outside)
        (root / "link-file.pdf").symlink_to(outside / "secret.pdf")
        (root / "loop").symlink_to(root)
        events = adapter.changes(None).events
        assert {e.item.path for e in events} == {"/real.pdf"}
        for path in (
            "/link-file.pdf",
            "/link-dir/secret.pdf",
            "/../outside/secret.pdf",
        ):
            item = SourceItem(external_id="x", path=path)
            with pytest.raises(ItemNotFound):
                adapter.open_stream(item)
            with pytest.raises(ItemNotFound), adapter.fetch(item):
                pass  # pragma: no cover
            assert not adapter.exists(item)

    def test_fetch_yields_real_path_without_copy(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        f = write(root, "/doc.pdf", b"x")
        item = adapter.changes(None).events[0].item
        with adapter.fetch(item) as path:
            assert path == f
        assert f.exists()
        assert not conf.tmp_dir().exists() or not any(conf.tmp_dir().iterdir())

    def test_missing_root_is_unavailable(self, tmp_path: Path) -> None:
        adapter = LocalFolderAdapter(FakeDrive(str(tmp_path / "not-mounted")))
        with pytest.raises(SourceUnavailable):
            adapter.changes(None)
        with pytest.raises(SourceUnavailable):
            adapter.exists(SourceItem(external_id="1", path="/a.pdf"))
        assert adapter.warnings() == []

    def test_unreadable_file_is_unavailable(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
        monkeypatch,
    ) -> None:
        write(root, "/a.pdf", b"a")
        item = adapter.changes(None).events[0].item

        def denied(self, *args, **kwargs):
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "open", denied)
        with pytest.raises(SourceUnavailable):
            adapter.open_stream(item)

    def test_never_attempts_to_write(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
        monkeypatch,
    ) -> None:
        """Full cycle with every write primitive guarded for paths in the root."""
        write(root, "/a.pdf", b"a")
        write(root, "/Sub/b.pdf", b"b")
        resolved_root = root.resolve()

        def inside(path) -> bool:
            try:
                Path(os.fsdecode(path)).resolve().relative_to(resolved_root)
            except (ValueError, TypeError):
                return False
            return True

        real_open = builtins.open
        real_os_open = os.open
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

        def guarded_open(file, mode="r", *args, **kwargs):
            if (
                isinstance(file, (str, bytes, os.PathLike))
                and inside(file)
                and any(c in mode for c in "wax+")
            ):
                raise AssertionError(f"write attempt: {file} {mode}")
            return real_open(file, mode, *args, **kwargs)

        def guarded_os_open(path, flags, *args, **kwargs):
            if inside(path) and flags & write_flags:
                raise AssertionError(f"write attempt: {path}")
            return real_os_open(path, flags, *args, **kwargs)

        def forbid(name):
            real = getattr(os, name)

            def guard(*args, **kwargs):
                if any(
                    inside(a) for a in args if isinstance(a, (str, bytes, os.PathLike))
                ):
                    raise AssertionError(f"{name} in source root: {args}")
                return real(*args, **kwargs)

            return guard

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)
        for name in (
            "remove",
            "unlink",
            "rename",
            "replace",
            "rmdir",
            "mkdir",
            "utime",
            "chmod",
            "chown",
            "truncate",
        ):
            monkeypatch.setattr(os, name, forbid(name))

        first = adapter.changes(None)
        for event in first.events:
            assert adapter.exists(event.item)
            with adapter.open_stream(event.item) as s:
                s.read()
            with adapter.fetch(event.item) as p:
                p.read_bytes()
        adapter.changes(first.cursor)
        adapter.warnings()


@contextlib.contextmanager
def readonly_bind_mount(source: Path, target: Path) -> Iterator[Path]:
    target.mkdir()
    try:
        subprocess.run(
            ["mount", "--bind", str(source), str(target)],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("bind mounts not permitted in this environment")
    try:
        subprocess.run(
            ["mount", "-o", "remount,bind,ro", str(target)],
            check=True,
            capture_output=True,
        )
        yield target
    finally:
        subprocess.run(["umount", str(target)], check=False, capture_output=True)


class TestReadOnlyMount:
    def test_read_only_mount_works_and_has_no_warning(
        self,
        root: Path,
        tmp_path: Path,
    ) -> None:
        write(root, "/Docs/a.pdf", b"a")
        with readonly_bind_mount(root, tmp_path / "ro") as ro:
            adapter = LocalFolderAdapter(FakeDrive(str(ro)))
            assert not adapter.is_writable()
            assert adapter.warnings() == []
            first = adapter.changes(None)
            assert [e.item.path for e in first.events] == ["/Docs/a.pdf"]
            with adapter.open_stream(first.events[0].item) as s:
                assert s.read() == b"a"
            write(root, "/Docs/b.pdf", b"b")
            batch = adapter.changes(first.cursor)
            assert [e.item.path for e in batch.events] == ["/Docs/b.pdf"]

    def test_writable_folder_warns(
        self,
        root: Path,
        adapter: LocalFolderAdapter,
    ) -> None:
        assert adapter.is_writable()
        warnings = adapter.warnings()
        assert len(warnings) == 1
        assert str(root) in warnings[0]

    def test_no_warning_if_the_mode_writes(self, root: Path) -> None:
        for mode in ("upload_only", "move_rename", "move_rename_delete"):
            assert LocalFolderAdapter(FakeDrive(str(root), mode=mode)).warnings() == []

    def test_mode_that_writes_needs_a_writable_folder(
        self,
        root: Path,
        tmp_path: Path,
    ) -> None:
        write(root, "/a.pdf", b"a")
        upload = tmp_path / "new.pdf"
        upload.write_bytes(b"new")
        with readonly_bind_mount(root, tmp_path / "ro") as ro:
            adapter = LocalFolderAdapter(FakeDrive(str(ro), mode="move_rename"))
            (warning,) = adapter.warnings()
            assert "may not write" in warning
            item = adapter.stat_path("/a.pdf")
            with pytest.raises(OperationRefused, match="mounted writable"):
                adapter.move(item, "/", "b.pdf")
            with pytest.raises(OperationRefused, match="mounted writable"):
                adapter.move(item, "/New", "a.pdf")
            with pytest.raises(OperationRefused, match="mounted writable"):
                adapter.delete(item)
            with pytest.raises(OperationRefused, match="mounted writable"):
                adapter.upload("/", "new.pdf", upload)
        assert [p.name for p in root.iterdir()] == ["a.pdf"]


class TestNativePaths:
    @pytest.fixture
    def nested(self, root: Path) -> LocalFolderAdapter:
        (root / "Documents").mkdir()
        return LocalFolderAdapter(FakeDrive(str(root), "/Documents"))

    def test_paths_below_root(self, nested: LocalFolderAdapter) -> None:
        base = nested.root.as_posix()
        assert nested.native_to_source_path(f"{base}/Scans/**") == "/Scans/**"
        assert nested.native_to_source_path(base) == "/"
        assert nested.native_to_source_path(base + "/") == "/"

    def test_relative_and_source_paths_are_not_native(
        self,
        nested: LocalFolderAdapter,
    ) -> None:
        assert nested.native_to_source_path("Scans/**") is None
        assert nested.native_to_source_path("/Scans/**") is None

    def test_path_outside_root_rejected(
        self,
        nested: LocalFolderAdapter,
        root: Path,
    ) -> None:
        first = nested.root.parts[1]
        with pytest.raises(ValueError, match="outside"):
            nested.native_to_source_path(f"/{first}/somewhere/else/**")
        with pytest.raises(ValueError, match="outside"):
            nested.native_to_source_path(f"{root.as_posix()}/Other/**")

    def test_with_rule_engine(self, nested: LocalFolderAdapter) -> None:
        base = nested.root.as_posix()
        assert normalize(None, f"{base}/Scans/", adapter=nested) == "/Scans/"
        assert (
            normalize(None, f"{base}\\Scans\\**".replace("/", "\\"), adapter=nested)
            == "/Scans/**"
        )
        with pytest.raises(InvalidRule):
            normalize(None, f"/{nested.root.parts[1]}/nope/**", adapter=nested)
