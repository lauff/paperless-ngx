"""In-memory adapter for tests of the core and of the contract suite.

``DummyBackend`` simulates a drive with stable IDs and a change log.
``DummyAdapter`` reads it through the ``SourceAdapter`` interface. Tests
mutate the backend directly (``create``/``modify``/``move``/``delete``), the
way a user would in OneDrive or on disk.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import itertools
import posixpath
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO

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
from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported

if TYPE_CHECKING:
    from pathlib import Path


@dataclass
class _File:
    external_id: str
    path: str
    content: bytes
    version: int = 1
    modified: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class DummyBackend:
    """A fake drive: files by ID plus an append-only change log."""

    files: dict[str, _File] = field(default_factory=dict)
    log: list[tuple[ChangeType, str, str | None]] = field(default_factory=list)
    available: bool = True
    page_size: int = 1000
    #: Files that were deleted through paperless, by ID.
    recycle_bin: dict[str, _File] = field(default_factory=dict)
    #: IDs of files that are open in another program.
    locked: set[str] = field(default_factory=set)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    # --- user operations (outside paperless) ---

    def create(self, path: str, content: bytes) -> str:
        path = normalize_path(path)
        if self._by_path(path) is not None:
            msg = f"exists: {path}"
            raise FileExistsError(msg)
        ext_id = f"id-{next(self._ids)}"
        self.files[ext_id] = _File(ext_id, path, content)
        self.log.append((ChangeType.CREATED, ext_id, None))
        return ext_id

    def modify(self, path: str, content: bytes) -> None:
        f = self._require(path)
        f.content = content
        f.version += 1
        f.modified = datetime.now(UTC)
        self.log.append((ChangeType.MODIFIED, f.external_id, None))

    def move(self, old: str, new: str) -> None:
        f = self._require(old)
        old_path = f.path
        f.path = normalize_path(new)
        self.log.append((ChangeType.MOVED, f.external_id, old_path))

    def delete(self, path: str) -> None:
        f = self._require(path)
        del self.files[f.external_id]
        self.log.append((ChangeType.DELETED, f.external_id, f.path))

    def put_back(self, external_id: str, path: str | None = None) -> None:
        """Restore a file from the recycle bin."""
        f = self.recycle_bin.pop(external_id)
        f.path = path or f.path
        self.files[external_id] = f
        self.log.append((ChangeType.CREATED, external_id, None))

    def snapshot(self) -> dict[str, tuple[str, bytes]]:
        return {i: (f.path, f.content) for i, f in self.files.items()}

    # --- helpers ---

    def _by_path(self, path: str) -> _File | None:
        path = normalize_path(path).casefold()
        for f in self.files.values():
            if f.path.casefold() == path:
                return f
        return None

    def _require(self, path: str) -> _File:
        f = self._by_path(path)
        if f is None:
            raise FileNotFoundError(path)
        return f

    def item(self, f: _File) -> SourceItem:
        return SourceItem(
            external_id=f.external_id,
            path=f.path,
            size=len(f.content),
            mime_type=None,
            etag=f"{f.external_id}.{f.version}",
            ctag=f"c{f.version}",
            sha256=hashlib.sha256(f.content).hexdigest(),
            modified=f.modified,
        )


class DummyAdapter(SourceAdapter):
    """Adapter over a :class:`DummyBackend` (``drive.backend``).

    Cursor format: ``"<log position>"`` for incremental runs and
    ``"full:<offset>:<log position>"`` while paging through a full listing.
    """

    type_key = "dummy"
    display_name = "Dummy (tests)"
    capabilities = Capabilities(
        push_notifications=False,
        stable_ids=True,
        upload=True,
        move=True,
        delete=True,
        recycle_bin=True,
        streaming=True,
        preview=True,
    )

    def list_paths(self, limit: int | None = None):
        self._check()
        paths = sorted(f.path for f in self.backend.files.values())
        return iter(paths if limit is None else paths[:limit])

    @property
    def backend(self) -> DummyBackend:
        return self.drive.backend

    def _check(self) -> None:
        if not self.backend.available:
            msg = "dummy backend offline"
            raise SourceUnavailable(msg)

    def changes(self, cursor: str | None) -> ChangeBatch:
        self._check()
        b = self.backend
        if cursor is None or not self._valid(cursor):
            return self._full_page(0, len(b.log))
        if cursor.startswith("full:"):
            _, offset, pos = cursor.split(":")
            return self._full_page(int(offset), int(pos))
        pos = int(cursor)
        events: list[ChangeEvent] = []
        for change, ext_id, old_path in b.log[pos : pos + b.page_size]:
            f = b.files.get(ext_id)
            if change is ChangeType.DELETED or f is None:
                events.append(
                    ChangeEvent(
                        ChangeType.DELETED,
                        SourceItem(external_id=ext_id, path=old_path or ""),
                    ),
                )
            else:
                events.append(
                    ChangeEvent(
                        change,
                        b.item(f),
                        old_path=old_path if change is ChangeType.MOVED else None,
                    ),
                )
        new_pos = min(pos + b.page_size, len(b.log))
        return ChangeBatch(
            events=events,
            cursor=str(new_pos),
            reset=False,
            has_more=new_pos < len(b.log),
        )

    def _valid(self, cursor: str) -> bool:
        try:
            if cursor.startswith("full:"):
                _, offset, pos = cursor.split(":")
                return int(offset) >= 0 and 0 <= int(pos) <= len(self.backend.log)
            return 0 <= int(cursor) <= len(self.backend.log)
        except ValueError:
            return False

    def _full_page(self, offset: int, pos: int) -> ChangeBatch:
        b = self.backend
        files = sorted(b.files.values(), key=lambda f: f.external_id)
        page = files[offset : offset + b.page_size]
        events = [ChangeEvent(ChangeType.CREATED, b.item(f)) for f in page]
        next_offset = offset + len(page)
        has_more = next_offset < len(files)
        cursor = f"full:{next_offset}:{pos}" if has_more else str(pos)
        return ChangeBatch(
            events=events,
            cursor=cursor,
            reset=True,
            has_more=has_more,
            resumed=offset > 0,
        )

    def _get(self, item: SourceItem) -> _File:
        self._check()
        f = self.backend.files.get(item.external_id)
        if f is None:
            raise ItemNotFound(item.external_id)
        return f

    def open_stream(self, item: SourceItem) -> BinaryIO:
        return io.BytesIO(self._get(item).content)

    def exists(self, item: SourceItem) -> bool:
        self._check()
        return item.external_id in self.backend.files

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        if not self.accepts_files:
            msg = "This source is read only."
            raise UploadNotSupported(msg)
        self._check()
        path = self._free_path(folder, name)
        ext_id = self.backend.create(path, file.read_bytes())
        return self.backend.item(self.backend.files[ext_id])

    def _free_path(self, folder: str, name: str, own: _File | None = None) -> str:
        path = posixpath.join(normalize_path(folder), checked_name(name))
        if self.backend._by_path(path) not in (None, own):
            raise NameTaken(path)
        return path

    def stat(self, item: SourceItem) -> SourceItem:
        # Like most sources: no SHA-256 without reading the file.
        return dataclasses.replace(self.backend.item(self._get(item)), sha256=None)

    def stat_path(self, path: str) -> SourceItem | None:
        self._check()
        f = self.backend._by_path(path)
        return None if f is None else self.stat(self.backend.item(f))

    def list_folder(self, folder: str) -> list[SourceItem]:
        self._check()
        return [
            self.stat(self.backend.item(f))
            for f in self.backend.files.values()
            if posixpath.dirname(f.path).casefold() == normalize_path(folder).casefold()
        ]

    def _unchanged(self, item: SourceItem) -> _File:
        f = self._get(item)
        if f.external_id in self.backend.locked:
            raise FileLocked(item.path)
        if self.backend.item(f).etag != item.etag:
            raise FileChanged(item.path)
        return f

    def move(self, item: SourceItem, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        f = self._unchanged(item)
        self.backend.move(f.path, self._free_path(folder, name, f))
        f.version += 1
        return self.stat(item)

    def delete(
        self,
        item: SourceItem,
        *,
        reason: Removal = Removal.MOVED,
    ) -> RemovedFile:
        self._check_may_remove(reason)
        f = self._unchanged(item)
        self.backend.delete(f.path)
        self.backend.recycle_bin[f.external_id] = f
        return self.find_removed(item)

    def find_removed(self, item: SourceItem) -> RemovedFile:
        return RemovedFile(
            place=RemovedTo.RECYCLE_BIN,
            external_id=item.external_id,
        )

    def restore(self, removed: RemovedFile, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        self._check()
        f = self.backend.recycle_bin.get(removed.external_id)
        if f is None:
            raise ItemNotFound(removed.external_id)
        path = self._free_path(folder, name)
        self.backend.put_back(f.external_id, path)
        return self.stat(self.backend.item(f))

    def discard_upload(self, item: SourceItem) -> None:
        if not self.accepts_files:
            raise OperationRefused("This source is read only.")
        self.backend.delete(self._unchanged(item).path)


@dataclass
class DummyDrive:
    """Minimal stand-in for ``SourceDrive`` in adapter-level tests."""

    backend: DummyBackend = field(default_factory=DummyBackend)
    mode: str = "move_rename"
