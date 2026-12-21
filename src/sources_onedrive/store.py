"""Local mirror of a drive's folder tree, kept outside every source.

Graph delta responses carry no paths (no ``parentReference.path``) and a
moved or renamed folder is reported without its descendants. To report
paths and ``MOVED`` events for every affected file, the adapter keeps the
tree (ID, parent, name, file metadata) in a small SQLite file below
``<DATA_DIR>/sources/onedrive/``.

Each applied delta page increases the store's *generation*; the adapter
cursor carries the generation it belongs to. A cursor from another
generation (the core did not persist the newest cursor, e.g. after a crash,
or the file was lost) cannot be applied safely, so the adapter falls back to
a full listing (``reset=True``), which the core handles without duplicates.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    parent_id TEXT,
    name TEXT NOT NULL,
    is_folder INTEGER NOT NULL,
    is_root INTEGER NOT NULL DEFAULT 0,
    size INTEGER,
    etag TEXT,
    ctag TEXT,
    mime TEXT,
    qxh TEXT,
    sha256 TEXT,
    sha1 TEXT,
    modified TEXT,
    web_url TEXT
);
CREATE INDEX IF NOT EXISTS items_parent ON items(parent_id);
"""


@dataclass(slots=True)
class Node:
    id: str
    parent_id: str | None
    name: str
    is_folder: bool
    is_root: bool = False
    size: int | None = None
    etag: str | None = None
    ctag: str | None = None
    mime: str | None = None
    qxh: str | None = None
    sha256: str | None = None
    sha1: str | None = None
    modified: str | None = None
    web_url: str | None = None

    def as_row(self) -> tuple:
        return (
            self.id,
            self.parent_id,
            self.name,
            int(self.is_folder),
            int(self.is_root),
            self.size,
            self.etag,
            self.ctag,
            self.mime,
            self.qxh,
            self.sha256,
            self.sha1,
            self.modified,
            self.web_url,
        )


# Literal SQL only (no string formatting); every value is a bound parameter.
SQL_GET = (
    "SELECT id, parent_id, name, is_folder, is_root, size, etag, ctag, mime, "
    "qxh, sha256, sha1, modified, web_url FROM items WHERE id = ?"
)
SQL_GET_MANY = (
    "SELECT id, parent_id, name, is_folder, is_root, size, etag, ctag, mime, "
    "qxh, sha256, sha1, modified, web_url FROM items "
    "WHERE id IN (SELECT value FROM json_each(?))"
)
SQL_PUT = (
    "INSERT OR REPLACE INTO items(id, parent_id, name, is_folder, is_root, size, "
    "etag, ctag, mime, qxh, sha256, sha1, modified, web_url) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)
SQL_ROOT = (
    "SELECT id, parent_id, name, is_folder, is_root, size, etag, ctag, mime, "
    "qxh, sha256, sha1, modified, web_url FROM items WHERE is_root = 1 LIMIT 1"
)
SQL_DESCENDANTS = (
    "WITH RECURSIVE sub(id) AS ("
    " SELECT id FROM items WHERE parent_id = ?"
    " UNION ALL"
    " SELECT items.id FROM items JOIN sub ON items.parent_id = sub.id"
    ") "
    "SELECT id, parent_id, name, is_folder, is_root, size, etag, ctag, mime, "
    "qxh, sha256, sha1, modified, web_url FROM items "
    "WHERE id IN (SELECT id FROM sub)"
)
SQL_FILES = (
    "SELECT id, parent_id, name, is_folder, is_root, size, etag, ctag, mime, "
    "qxh, sha256, sha1, modified, web_url FROM items WHERE is_folder = 0"
)


def _node(row: sqlite3.Row | tuple) -> Node:
    (
        id_,
        parent_id,
        name,
        is_folder,
        is_root,
        size,
        etag,
        ctag,
        mime,
        qxh,
        sha256,
        sha1,
        modified,
        web_url,
    ) = row
    return Node(
        id=id_,
        parent_id=parent_id,
        name=name,
        is_folder=bool(is_folder),
        is_root=bool(is_root),
        size=size,
        etag=etag,
        ctag=ctag,
        mime=mime,
        qxh=qxh,
        sha256=sha256,
        sha1=sha1,
        modified=modified,
        web_url=web_url,
    )


def store_path(base: Path, drive_key: str) -> Path:
    digest = hashlib.sha256(drive_key.encode()).hexdigest()[:24]
    return base / "onedrive" / f"{digest}.sqlite3"


class TreeStore:
    """SQLite mirror of one drive. Not thread-safe; one instance per sync."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # --- meta / generations ---

    def _meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_meta(self, key: str) -> str | None:
        """Adapter metadata that is not part of the tree (e.g. webhooks)."""
        return self._meta(f"x:{key}")

    def set_meta(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key=?", (f"x:{key}",))
        else:
            self._set_meta(f"x:{key}", value)

    @property
    def generation(self) -> int:
        return int(self._meta("generation") or 0)

    @property
    def epoch(self) -> str:
        """Random ID of the store contents; changes on every :meth:`clear`."""
        return self._meta("epoch") or ""

    def begin(self) -> None:
        self.db.execute("BEGIN IMMEDIATE")

    @property
    def complete(self) -> bool:
        """Whether the tree holds a full listing (the last applied page
        ended with a delta link), not only the first pages of one."""
        return self._meta("complete") == "1"

    def commit(self, *, complete: bool | None = None) -> int:
        """Finish a page: bump and return the generation. ``complete`` marks
        whether the listing reached its end with this page."""
        generation = self.generation + 1
        self._set_meta("generation", str(generation))
        if complete is not None:
            self._set_meta("complete", "1" if complete else "0")
        self.db.execute("COMMIT")
        return generation

    def rollback(self) -> None:
        if self.db.in_transaction:
            self.db.execute("ROLLBACK")

    def clear(self, epoch: str) -> None:
        """Forget the tree (start of a full listing). Inside a transaction.
        Metadata set with :meth:`set_meta` is kept."""
        self.db.execute("DELETE FROM items")
        self._set_meta("epoch", epoch)
        self._set_meta("generation", "0")
        self._set_meta("complete", "0")

    # --- items ---

    def get(self, item_id: str) -> Node | None:
        row = self.db.execute(SQL_GET, (item_id,)).fetchone()
        return _node(row) if row else None

    def get_many(self, ids: Iterable[str]) -> dict[str, Node]:
        result: dict[str, Node] = {}
        ids = list(ids)
        for start in range(0, len(ids), 500):
            chunk = json.dumps(ids[start : start + 500])
            for row in self.db.execute(SQL_GET_MANY, (chunk,)):
                node = _node(row)
                result[node.id] = node
        return result

    def put(self, node: Node) -> None:
        self.db.execute(SQL_PUT, node.as_row())

    def remove(self, ids: Iterable[str]) -> None:
        self.db.executemany("DELETE FROM items WHERE id=?", [(i,) for i in ids])

    def root(self) -> Node | None:
        row = self.db.execute(SQL_ROOT).fetchone()
        return _node(row) if row else None

    def descendants(self, folder_id: str) -> list[Node]:
        """All items below ``folder_id`` (not including it)."""
        rows = self.db.execute(SQL_DESCENDANTS, (folder_id,)).fetchall()
        return [_node(r) for r in rows]

    def files(self) -> Iterable[Node]:
        for row in self.db.execute(SQL_FILES):
            yield _node(row)

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM items").fetchone()[0]


class PathResolver:
    """Builds paths from the store, with a cache valid for one page."""

    def __init__(self, store: TreeStore) -> None:
        self.store = store
        self._cache: dict[str, str | None] = {}

    def path(self, item_id: str) -> str | None:
        """``/a/b/c`` of an item, ``/`` for the root, ``None`` if an ancestor
        is unknown (not mirrored yet or deleted)."""
        if item_id in self._cache:
            return self._cache[item_id]
        chain: list[Node] = []
        current: str | None = item_id
        result: str | None = None
        seen: set[str] = set()
        while current is not None:
            if current in self._cache:
                result = self._cache[current]
                break
            if current in seen:  # cycle: corrupt data
                result = None
                break
            seen.add(current)
            node = self.store.get(current)
            if node is None:
                result = None
                break
            if node.is_root:
                result = "/"
                self._cache[node.id] = "/"
                break
            chain.append(node)
            current = node.parent_id
        else:
            result = None
        for node in reversed(chain):
            if result is None:
                self._cache[node.id] = None
                continue
            result = result.rstrip("/") + "/" + node.name
            self._cache[node.id] = result
        return self._cache[item_id] if chain else result
