"""Adapter for a local folder or mount.

It lists the folder with ``os.scandir``, reads files opened in binary read mode
and yields the *real* path from ``fetch`` (no copy). Files are only created,
moved and removed if the mode of the drive allows it (:mod:`sources_local.writing`);
their content is never changed. State between runs (a snapshot of all files) is kept
outside the folder below ``<DATA_DIR>/sources/local/``.

Stable IDs: a file keeps its ID across runs as long as it can be matched,
in this order:

1. same path and same inode: unchanged or modified in place;
2. same inode, other path, same size and mtime: moved/renamed;
3. same path, other inode: replaced (e.g. "safe save" of editors), same ID;
4. same content (size + SHA-256) as a file that disappeared: moved,
   e.g. across file systems or by tools that copy and delete;
5. otherwise a new file with ID ``<device>:<inode>``.

Symbolic links are not followed, so the scan never leaves the root.
"""

from __future__ import annotations

import dataclasses
import logging
import mimetypes
import os
import re
import shutil
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO

from django.utils.translation import gettext_lazy as _

from documents.utils import compute_checksum
from sources import conf
from sources.adapters import Capabilities
from sources.adapters import ChangeBatch
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.adapters import Removal
from sources.adapters import RemovedFile
from sources.adapters import RemovedTo
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.adapters import checked_name
from sources.adapters import normalize_path
from sources.deletion import known_in_trash
from sources.exceptions import FileChanged
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.exceptions import SourceError
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported
from sources.hashing import hash_file
from sources.targets import Target
from sources.targets import free_names
from sources.targets import is_at
from sources_local.snapshot import Entry
from sources_local.snapshot import SnapshotStore
from sources_local.snapshot import file_id
from sources_local.writing import checked_folder
from sources_local.writing import created_folder
from sources_local.writing import rename_no_replace
from sources_local.writing import translated_errors

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger("paperless.sources.local")

#: Uploads are written to a file with this name first (never indexed: the type
#: is not supported). Leftovers of a crash are removed after a day.
TEMP_PREFIX = ".paperless-"
TEMP_SUFFIX = ".tmp"
TEMP_MAX_AGE = 24 * 60 * 60


class LocalFolderAdapter(SourceAdapter):
    """Adapter for ``drive.external_id`` (mount path) + ``drive.root_path``."""

    type_key = "local"
    display_name = _("Local folder")
    capabilities = Capabilities(
        push_notifications=False,
        stable_ids=True,
        upload=True,
        move=True,
        delete=True,
        streaming=True,
        preview=True,
    )

    def __init__(self, drive: Any) -> None:
        super().__init__(drive)
        self.mount = Path(drive.external_id)
        self.root = self.protected_root(drive)
        self.store = SnapshotStore(conf.state_dir(), str(self.root))

    @classmethod
    def protected_root(cls, drive: Any) -> Path:
        """Folder of ``drive`` on this machine, which nothing but this adapter
        may write to (see ``sources.protection``)."""
        root_path = getattr(drive, "root_path", "/") or "/"
        return Path(drive.external_id) / normalize_path(root_path).lstrip("/")

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _check_root(self) -> None:
        if not self.root.is_dir():
            msg = f"Folder {self.root} is not available"
            raise SourceUnavailable(msg)

    def _real_path(self, source_path: str) -> Path:
        """Real path for a source path; refuses anything outside the root."""
        try:
            relative = normalize_path(source_path).lstrip("/")
        except ValueError:
            raise ItemNotFound(source_path) from None
        path = self.root / relative
        resolved_root = self.root.resolve()
        try:
            path.resolve().relative_to(resolved_root)
        except ValueError:
            raise ItemNotFound(source_path) from None
        return path

    def _walk(self) -> Iterator[tuple[str, os.DirEntry[str]]]:
        """Regular files below the root (no symlinks) as (source path, entry)."""
        stack = [self.root]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as it:
                    entries = list(it)
            except OSError as exc:
                if folder == self.root:
                    raise SourceUnavailable(str(exc)) from exc
                logger.warning("Cannot list %s: %s", folder, exc)
                continue
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        rel = Path(entry.path).relative_to(self.root).as_posix()
                        yield "/" + rel, entry
                except OSError as exc:  # pragma: no cover - race with deletion
                    logger.debug("Skipping %s: %s", entry.path, exc)

    def _scan(self) -> dict[str, os.stat_result]:
        """All regular files below the root (no symlinks), by source path."""
        found: dict[str, os.stat_result] = {}
        for path, entry in self._walk():
            try:
                found[path] = entry.stat(follow_symlinks=False)
            except OSError as exc:  # pragma: no cover - race with deletion
                logger.debug("Skipping %s: %s", entry.path, exc)
        return found

    def _hash(self, path: str) -> tuple[str, str] | None:
        try:
            sha, qxh, _ = hash_file(self.root / path.lstrip("/"))
        except OSError as exc:  # vanished or unreadable since the scan
            logger.warning("Cannot read %s: %s", path, exc)
            return None
        return sha, qxh

    @staticmethod
    def _item(path: str, entry: Entry) -> SourceItem:
        mime, _ = mimetypes.guess_type(PurePosixPath(path).name)
        return SourceItem(
            external_id=entry.id,
            path=path,
            size=entry.size,
            mime_type=mime,
            etag=f"{entry.size}-{entry.mtime_ns}",
            ctag=entry.sha256,
            sha256=entry.sha256,
            source_hash=entry.qxh,
            modified=datetime.fromtimestamp(entry.mtime_ns / 1e9, tz=UTC),
            extra={"inode": entry.ino, "device": entry.dev},
        )

    # ------------------------------------------------------------------
    # SourceAdapter
    # ------------------------------------------------------------------

    def changes(self, cursor: str | None) -> ChangeBatch:
        self._check_root()
        old = self.store.load(cursor)
        reset = old is None
        old = old or {}
        current = self._scan()

        new: dict[str, Entry] = {}
        events: list[ChangeEvent] = []
        unmatched_old = dict(old)  # path -> entry
        old_by_inode = {(e.dev, e.ino): p for p, e in old.items()}
        pending: dict[str, os.stat_result] = {}

        def make(st: os.stat_result, ident: str, hashes: tuple[str, str]) -> Entry:
            return Entry(
                ident,
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mtime_ns,
                *hashes,
            )

        # 1. same path + same inode
        for path, st in current.items():
            prev = old.get(path)
            if prev is not None and (prev.dev, prev.ino) == (st.st_dev, st.st_ino):
                unmatched_old.pop(path, None)
                if (prev.size, prev.mtime_ns) == (st.st_size, st.st_mtime_ns):
                    new[path] = prev
                    continue
                hashes = self._hash(path)
                if hashes is None:
                    continue
                new[path] = make(st, prev.id, hashes)
                if hashes[0] != prev.sha256:
                    events.append(
                        ChangeEvent(ChangeType.MODIFIED, self._item(path, new[path])),
                    )
            else:
                pending[path] = st

        # 2. same inode, other path, unchanged size/mtime -> moved
        for path, st in list(pending.items()):
            old_path = old_by_inode.get((st.st_dev, st.st_ino))
            prev = unmatched_old.get(old_path) if old_path else None
            if (
                prev is not None
                and old_path not in current
                and (prev.size, prev.mtime_ns) == (st.st_size, st.st_mtime_ns)
            ):
                unmatched_old.pop(old_path)
                del pending[path]
                new[path] = make(st, prev.id, (prev.sha256, prev.qxh))
                events.append(
                    ChangeEvent(
                        ChangeType.MOVED,
                        self._item(path, new[path]),
                        old_path=old_path,
                    ),
                )

        # 3. same path, other inode -> replaced in place
        for path, st in list(pending.items()):
            prev = unmatched_old.get(path)
            if prev is None:
                continue
            hashes = self._hash(path)
            del pending[path]
            unmatched_old.pop(path)
            if hashes is None:
                continue
            new[path] = make(st, prev.id, hashes)
            if hashes[0] != prev.sha256:
                events.append(
                    ChangeEvent(ChangeType.MODIFIED, self._item(path, new[path])),
                )

        # 4./5. remaining: match by content against disappeared files, else new
        by_content: dict[tuple[int, str], list[str]] = {}
        for p, e in unmatched_old.items():
            by_content.setdefault((e.size, e.sha256), []).append(p)
        used_ids = {e.id for e in new.values()} | {e.id for e in unmatched_old.values()}
        for path in sorted(pending):
            st = pending[path]
            hashes = self._hash(path)
            if hashes is None:
                continue
            candidates = by_content.get((st.st_size, hashes[0]))
            if candidates and not reset:
                old_path = candidates.pop(0)
                prev = unmatched_old.pop(old_path)
                new[path] = make(st, prev.id, hashes)
                events.append(
                    ChangeEvent(
                        ChangeType.MOVED,
                        self._item(path, new[path]),
                        old_path=old_path,
                    ),
                )
                continue
            ident = file_id(st)
            suffix = 1
            while ident in used_ids:  # inode reuse while the old ID is still known
                suffix += 1
                ident = f"{file_id(st)}#{suffix}"
            used_ids.add(ident)
            new[path] = make(st, ident, hashes)
            events.append(ChangeEvent(ChangeType.CREATED, self._item(path, new[path])))

        if not reset:
            for path, prev in unmatched_old.items():
                events.append(ChangeEvent(ChangeType.DELETED, self._item(path, prev)))

        token = self.store.save(new)
        return ChangeBatch(events=events, cursor=token, reset=reset, has_more=False)

    def list_paths(self, limit: int | None = None) -> Iterator[str]:
        """Source paths of all files: one directory walk, no hashing, no state."""
        self._check_root()
        for count, (path, _entry) in enumerate(self._walk(), start=1):
            yield path
            if limit is not None and count >= limit:
                return

    def open_stream(self, item: SourceItem) -> BinaryIO:
        path = self._real_path(item.path)
        try:
            if path.is_symlink() or not path.is_file():
                raise ItemNotFound(item.path)
            return path.open("rb")
        except FileNotFoundError:
            raise ItemNotFound(item.path) from None
        except PermissionError as exc:
            raise SourceUnavailable(str(exc)) from exc

    def exists(self, item: SourceItem) -> bool:
        self._check_root()
        try:
            path = self._real_path(item.path)
        except ItemNotFound:
            return False
        return path.is_file() and not path.is_symlink()

    @contextmanager
    def fetch(self, item: SourceItem) -> Iterator[Path]:
        """Yield the real file (no copy). Callers must treat it as read-only."""
        path = self._real_path(item.path)
        if path.is_symlink() or not path.is_file():
            raise ItemNotFound(item.path)
        yield path

    # ------------------------------------------------------------------
    # writing, only as far as the mode allows
    # ------------------------------------------------------------------

    def _stat_item(
        self,
        path: str,
        info: os.stat_result,
        *,
        external_id: str = "",
        sha256: str | None = None,
        source_hash: str | None = None,
    ) -> SourceItem:
        mime, _ = mimetypes.guess_type(PurePosixPath(path).name)
        return SourceItem(
            external_id=external_id or file_id(info),
            path=path,
            size=info.st_size,
            mime_type=mime,
            etag=f"{info.st_size}-{info.st_mtime_ns}",
            ctag=sha256,
            sha256=sha256,
            source_hash=source_hash,
            modified=datetime.fromtimestamp(info.st_mtime_ns / 1e9, tz=UTC),
        )

    def _regular_file(self, source_path: str) -> tuple[Path, os.stat_result]:
        path = self._real_path(source_path)
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            raise ItemNotFound(source_path) from None
        except OSError as exc:
            raise SourceUnavailable(str(exc)) from exc
        if not stat.S_ISREG(info.st_mode):
            raise ItemNotFound(source_path)
        return path, info

    def stat(self, item: SourceItem) -> SourceItem:
        self._check_root()
        _path, info = self._regular_file(item.path)
        return self._stat_item(item.path, info, external_id=item.external_id)

    def stat_path(self, path: str) -> SourceItem | None:
        self._check_root()
        try:
            _path, info = self._regular_file(path)
        except ItemNotFound:
            return None
        return self._stat_item(path, info)

    def list_folder(self, folder: str) -> list[SourceItem]:
        self._check_root()
        found = []
        path = checked_folder(self.root, normalize_path(folder))
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        source_path = PurePosixPath(folder, entry.name).as_posix()
                        found.append(
                            self._stat_item(
                                source_path,
                                entry.stat(follow_symlinks=False),
                            ),
                        )
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise SourceUnavailable(str(exc)) from exc
        return found

    def _unchanged(self, item: SourceItem) -> tuple[Path, os.stat_result]:
        path, info = self._regular_file(item.path)
        if item.etag != f"{info.st_size}-{info.st_mtime_ns}":
            raise FileChanged(item.path)
        return path, info

    def move(self, item: SourceItem, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        self._check_root()
        folder = normalize_path(folder)
        target = checked_folder(self.root, folder) / checked_name(name)
        with translated_errors(item.path):
            path, info = self._unchanged(item)
            with created_folder(target.parent):
                rename_no_replace(path, target)
        source_path = PurePosixPath(folder, name).as_posix()
        logger.info("Moved %s to %s in %s", item.path, source_path, self.root)
        return self._stat_item(source_path, info, external_id=item.external_id)

    def move_directly(
        self,
        item: SourceItem,
        target: SourceAdapter,
        folder: str,
        name: str,
    ) -> SourceItem | None:
        """A rename, if both folders are on the same file system."""
        if not isinstance(target, LocalFolderAdapter):
            return None
        self._check_may_move()
        if not target.accepts_files:
            raise OperationRefused("The mode of the target does not allow new files.")
        self._check_root()
        target._check_root()
        folder = normalize_path(folder)
        new_path = checked_folder(target.root, folder) / checked_name(name)
        try:
            with translated_errors(item.path):
                path, info = self._unchanged(item)
                with created_folder(new_path.parent):
                    rename_no_replace(path, new_path)
        except NotAtomic:
            return None
        source_path = PurePosixPath(folder, name).as_posix()
        logger.info("Moved %s to %s", path, new_path)
        return target._stat_item(source_path, info)

    def delete(
        self,
        item: SourceItem,
        *,
        reason: Removal = Removal.MOVED,
    ) -> RemovedFile:
        self._check_may_remove(reason)
        if reason != Removal.MOVED and self.trash_folder:
            return self._move_to_trash(item)
        self._remove(item)
        return RemovedFile()

    # --- Paperless trash folder (#194) ---

    @property
    def trash_folder(self) -> str:
        return getattr(self.drive, "trash_folder", "") or ""

    def _move_to_trash(self, item: SourceItem) -> RemovedFile:
        for name in free_names(item.name):
            try:
                moved = self.move(item, self.trash_folder, name)
            except NameTaken:
                continue
            except NotAtomic:
                try:
                    moved = self._copy_to_trash(item, name)
                except NameTaken:
                    continue
            return self._removed(moved)
        raise OperationRefused("There are too many files with this name in the trash.")

    def _copy_to_trash(self, item: SourceItem, name: str) -> SourceItem:
        """The trash folder is on another file system: copy, check, remove."""
        path, _info = self._unchanged(item)
        earlier = self._in_trash(item)
        if earlier is not None:  # by an attempt that was interrupted
            self._remove(item)
            return self._trashed(earlier)
        copied = self.upload(self.trash_folder, name, path)
        try:
            self._remove(item)
        except SourceError:
            self._remove(copied)
            raise
        return copied

    @staticmethod
    def _removed(item: SourceItem) -> RemovedFile:
        return RemovedFile(
            place=RemovedTo.TRASH_FOLDER,
            external_id=item.external_id,
            path=item.path,
            size=item.size,
            etag=item.etag or "",
        )

    def _in_trash(self, item: SourceItem) -> RemovedFile | None:
        """``item`` in the trash folder: same size, time and name, apart from the
        number for a name that was taken, and not known as another file."""
        if not self.trash_folder:
            return None
        known = known_in_trash(self.drive)
        target = Target(self.drive, self.trash_folder, item.name)
        return next(
            (
                self._removed(found)
                for found in self.list_folder(self.trash_folder)
                if found.etag == item.etag
                and found.path not in known
                and is_at(found.path, target)
            ),
            None,
        )

    def find_removed(self, item: SourceItem) -> RemovedFile:
        return self._in_trash(item) or RemovedFile()

    def _trashed(self, removed: RemovedFile) -> SourceItem:
        """The file in the trash folder, if it still is the one put there."""
        if removed.place != RemovedTo.TRASH_FOLDER or not removed.path:
            raise ItemNotFound(removed.path)
        found = self.stat_path(removed.path)
        if found is None or found.etag != removed.etag:
            raise ItemNotFound(removed.path)
        return dataclasses.replace(found, external_id=removed.external_id)

    def restore(self, removed: RemovedFile, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        item = self._trashed(removed)
        try:
            return self.move(item, folder, name)
        except NotAtomic:
            restored = self.upload(folder, name, self._real_path(item.path))
            self._remove(item)
            return restored

    def purge(self, removed: RemovedFile) -> None:
        self._check_may_remove(Removal.DOCUMENT)
        try:
            item = self._trashed(removed)
        except ItemNotFound:
            return
        self._remove(item)

    def discard_upload(self, item: SourceItem) -> None:
        if not self.accepts_files:
            raise OperationRefused("This source is read only.")
        self._remove(item)

    def _remove(self, item: SourceItem) -> None:
        self._check_root()
        with translated_errors(item.path):
            path, _info = self._unchanged(item)
            path.unlink()
        logger.info("Removed %s from %s", item.path, self.root)

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        """Write a temporary file, check it, then give it its name."""
        if not self.accepts_files:
            msg = "This source is read only."
            raise UploadNotSupported(msg)
        self._check_root()
        folder = normalize_path(folder)
        target = checked_folder(self.root, folder) / checked_name(name)
        source_path = PurePosixPath(folder, name).as_posix()
        if target.is_symlink() or target.exists():
            raise NameTaken(source_path)
        temporary = target.parent / f"{TEMP_PREFIX}{uuid.uuid4().hex}{TEMP_SUFFIX}"
        with translated_errors(source_path), created_folder(target.parent):
            self._remove_leftovers(target.parent)
            try:
                with file.open("rb") as source, temporary.open("xb") as copy:
                    shutil.copyfileobj(source, copy, length=1024 * 1024)
                    copy.flush()
                    os.fsync(copy.fileno())
                if compute_checksum(temporary) != compute_checksum(file):
                    msg = f"The copy of {name} is not identical to the original"
                    raise SourceUnavailable(msg)
                times = file.stat()
                os.utime(temporary, ns=(times.st_atime_ns, times.st_mtime_ns))
                rename_no_replace(temporary, target)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            sha256, qxh, _size = hash_file(target)
            info = target.lstat()
        logger.info("Uploaded new file %s to %s", source_path, self.root)
        return self._stat_item(source_path, info, sha256=sha256, source_hash=qxh)

    @staticmethod
    def _remove_leftovers(folder: Path) -> None:
        """Temporary files of uploads that were interrupted."""
        for path in folder.glob(f"{TEMP_PREFIX}*{TEMP_SUFFIX}"):
            identifier = path.name[len(TEMP_PREFIX) : -len(TEMP_SUFFIX)]
            if (
                re.fullmatch(r"[0-9a-f]{32}", identifier)
                and not path.is_symlink()
                and time.time() - path.stat().st_ctime > TEMP_MAX_AGE
            ):
                path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # health and path rules
    # ------------------------------------------------------------------

    def is_writable(self) -> bool:
        try:
            if os.statvfs(self.root).f_flag & os.ST_RDONLY:
                return False
        except OSError:
            return False
        return os.access(self.root, os.W_OK)

    def warnings(self) -> list[str]:
        if not self.root.is_dir():
            return []
        if self.accepts_files:
            if self.is_writable():
                return []
            message = _(
                "Paperless may not write to the folder %(root)s, so files are "
                "neither stored nor moved there. Mount it writable (without "
                "':ro' in docker-compose), or set the mode to Read Only.",
            )
        elif self.is_writable():
            message = _(
                "The folder %(root)s is writable. Paperless does not write to a "
                "Read Only source, but mounting it read-only (e.g. ':ro' in "
                "docker-compose) is recommended.",
            )
        else:
            return []
        return [str(message % {"root": self.root})]

    def native_to_source_path(self, native: str) -> str | None:
        """Translate an absolute file system path below the folder.

        Returns ``None`` for expressions that are not file system paths of
        this mount (they are then treated as source-root paths). Raises
        ``ValueError`` for paths that point into the mount's parent
        hierarchy but outside the folder.
        """
        candidate = native.replace("\\", "/")
        if not candidate.startswith("/"):
            return None
        root = self.root.as_posix().rstrip("/")
        stripped = candidate.rstrip("/") or "/"
        if stripped == root:
            return "/"
        if candidate.startswith(root + "/"):
            return candidate[len(root) :]
        first = PurePosixPath(root).parts[1:2]
        parts = PurePosixPath(candidate).parts[1:2]
        if first and parts == first and not (self.root / first[0]).exists():
            msg = f"{native} is outside the source folder {root}"
            raise ValueError(msg)
        return None
