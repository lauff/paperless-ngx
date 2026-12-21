"""Adapter for a local folder or (read-only) mount.

The adapter never writes to the folder: it lists it with ``os.scandir``,
reads files opened in binary read mode and yields the *real* path from
``fetch`` (no copy). State between runs (a snapshot of all files) is kept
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

import logging
import mimetypes
import os
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO

from django.utils.translation import gettext_lazy as _

from sources import conf
from sources.adapters import Capabilities
from sources.adapters import ChangeBatch
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.adapters import normalize_path
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.hashing import hash_file
from sources_local.snapshot import Entry
from sources_local.snapshot import SnapshotStore
from sources_local.snapshot import file_id

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger("paperless.sources.local")


class LocalFolderAdapter(SourceAdapter):
    """Read-only adapter for ``drive.external_id`` (mount path) + ``drive.root_path``."""

    type_key = "local"
    display_name = _("Local folder")
    capabilities = Capabilities(
        push_notifications=False,
        stable_ids=True,
        upload=False,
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
        """Folder of ``drive`` on this machine, which paperless never writes to
        (see ``sources.protection``)."""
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
        if self.root.is_dir() and self.is_writable():
            return [
                str(
                    _(
                        "The folder %(root)s is writable. paperless never writes "
                        "to it, but mounting it read-only (e.g. ':ro' in "
                        "docker-compose) is recommended.",
                    )
                    % {"root": self.root},
                ),
            ]
        return []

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
