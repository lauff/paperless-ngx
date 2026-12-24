"""Adapter for OneDrive (personal and business) and SharePoint libraries.

One adapter instance is bound to one ``SourceDrive``:

* ``drive.external_id`` is the Graph drive ID, ``drive.root_path`` an
  optional root folder inside the drive, ``drive.web_url`` the drive's web
  URL (for path rules with pasted URLs), ``drive.account`` the
  ``SourceAccount`` whose encrypted credentials hold the refresh token.
* :meth:`changes` maps the Graph delta query to change events (#28). The
  folder tree is mirrored in a local SQLite file
  (:mod:`sources_onedrive.store`), because delta responses carry no paths and
  report a moved folder without its children. Moving a folder therefore
  yields one ``MOVED`` event per contained file, without downloading them.
* :meth:`open_stream` / :meth:`fetch` stream content from the
  pre-authenticated download URL with integrity checks (#29).
* The class methods connect accounts and list drives (#25, #27); they are
  called by the generic views of the core (``sources.connect``).

* :meth:`move`, :meth:`delete` and :meth:`upload` change files as far as the
  mode of the drive allows (:mod:`sources_onedrive.moving`,
  :mod:`sources_onedrive.uploads`).

Read operations never change anything in OneDrive. Item IDs are stable, so
moves and renames are reported as ``MOVED`` with the same ``external_id``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
import uuid
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO
from urllib.parse import parse_qs
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlsplit

from django.utils.translation import gettext_lazy as _

from sources import conf as sources_conf
from sources.adapters import Capabilities
from sources.adapters import ChangeBatch
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.adapters import KnownPaths
from sources.adapters import Removal
from sources.adapters import RemovedFile
from sources.adapters import RemovedTo
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.adapters import checked_name
from sources.adapters import normalize_path
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import RestoreByHand
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported
from sources_onedrive import discovery
from sources_onedrive import moving
from sources_onedrive import oauth
from sources_onedrive.client import GraphClient
from sources_onedrive.client import ResyncRequired
from sources_onedrive.store import Node
from sources_onedrive.store import PathResolver
from sources_onedrive.store import TreeStore
from sources_onedrive.store import store_path
from sources_onedrive.streams import open_download
from sources_onedrive.uploads import upload_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from pathlib import Path

    from sources.connect import AccountInfo
    from sources.connect import AuthStart
    from sources.connect import AvailableDrive
    from sources.connect import FolderEntry

logger = logging.getLogger("paperless.sources.onedrive")

CURSOR_VERSION = 1


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def node_from_entry(entry: dict[str, Any]) -> Node | None:
    """Tree node of a (non-deleted) delta entry, ``None`` for entries that
    are neither files nor folders (e.g. shortcuts to shared items)."""
    is_root = "root" in entry
    is_folder = is_root or "folder" in entry or "package" in entry
    file_facet = entry.get("file")
    if not is_folder and file_facet is None:
        return None
    if "remoteItem" in entry:
        return None  # shortcut to an item in another drive
    hashes = (file_facet or {}).get("hashes") or {}
    sha256 = hashes.get("sha256Hash")
    sha1 = hashes.get("sha1Hash")
    return Node(
        id=entry["id"],
        parent_id=None if is_root else (entry.get("parentReference") or {}).get("id"),
        name="" if is_root else entry.get("name", ""),
        is_folder=is_folder,
        is_root=is_root,
        size=None if is_folder else entry.get("size"),
        etag=entry.get("eTag"),
        ctag=entry.get("cTag"),
        mime=(file_facet or {}).get("mimeType"),
        qxh=hashes.get("quickXorHash"),
        sha256=sha256.lower() if sha256 else None,
        sha1=sha1.lower() if sha1 else None,
        modified=entry.get("lastModifiedDateTime"),
        web_url=entry.get("webUrl"),
    )


def content_changed(old: Node, new: Node) -> bool:
    """Whether the file content changed (not just its name or location)."""
    if old.qxh and new.qxh:
        return old.qxh != new.qxh or old.size != new.size
    if old.sha256 and new.sha256:
        return old.sha256 != new.sha256 or old.size != new.size
    if old.ctag and new.ctag:
        return old.ctag != new.ctag
    return (old.size, old.etag) != (new.size, new.etag)


def path_from_parent_reference(entry: dict[str, Any]) -> str | None:
    """Full path of a non-delta item response (``parentReference.path``)."""
    ref = (entry.get("parentReference") or {}).get("path")
    if not ref or "root:" not in ref:
        return None
    parent = unquote(ref.split("root:", 1)[1]) or "/"
    return parent.rstrip("/") + "/" + entry.get("name", "")


class OneDriveAdapter(SourceAdapter):
    type_key = "onedrive"
    display_name = _("OneDrive / SharePoint")
    capabilities = Capabilities(
        push_notifications=True,
        stable_ids=True,
        upload=True,
        move=True,
        delete=True,
        recycle_bin=True,
        streaming=True,
        preview=True,
        interactive_auth=True,
    )

    def __init__(
        self,
        drive: Any,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(drive)
        self.drive_id: str = drive.external_id
        self.root_path = normalize_path(getattr(drive, "root_path", "/") or "/")
        self.drive_web_url: str = getattr(drive, "web_url", "") or ""
        self._sleep = sleep
        self._client: GraphClient | None = None
        self._store: TreeStore | None = None

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------

    @property
    def client(self) -> GraphClient:
        if self._client is None:
            self._client = GraphClient(
                self.drive.account,
                sleep=self._sleep,
                interactive=self.interactive,
            )
        return self._client

    def _store_file(self) -> Path:
        key = "|".join(
            (self.drive_id, self.root_path, str(getattr(self.drive, "pk", ""))),
        )
        return store_path(sources_conf.state_dir(), key)

    @property
    def store(self) -> TreeStore:
        if self._store is None:
            self._store = TreeStore(self._store_file())
        return self._store

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._store is not None:
            self._store.close()
            self._store = None

    def __del__(self) -> None:  # pragma: no cover - best effort
        try:
            self.close()
        except Exception:
            pass

    def _drive_url(self, suffix: str) -> str:
        return f"/drives/{quote(self.drive_id, safe='')}{suffix}"

    def _relative(self, path: str | None) -> str | None:
        """Source path below the selected root folder, ``None`` if outside."""
        if path is None:
            return None
        if self.root_path == "/":
            return path if path != "/" else None
        root = self.root_path.casefold()
        folded = path.casefold()
        if folded.startswith(root + "/"):
            return path[len(self.root_path) :]
        return None

    def _item(self, node: Node, path: str) -> SourceItem:
        extra: dict[str, Any] = {}
        if node.web_url:
            extra["web_url"] = node.web_url
        if node.sha1:
            extra["sha1"] = node.sha1
        return SourceItem(
            external_id=node.id,
            path=path,
            size=node.size,
            mime_type=node.mime,
            etag=node.etag,
            ctag=node.ctag,
            sha256=node.sha256,
            source_hash=node.qxh,
            modified=_parse_time(node.modified),
            extra=extra,
        )

    # ------------------------------------------------------------------
    # changes (delta)
    # ------------------------------------------------------------------

    def _decode_cursor(self, cursor: str | None) -> dict[str, Any] | None:
        if not cursor:
            return None
        try:
            data = json.loads(cursor)
        except ValueError:
            return None
        if (
            not isinstance(data, dict)
            or data.get("v") != CURSOR_VERSION
            or not isinstance(data.get("l"), str)
            or data.get("d") != self.drive_id
        ):
            return None
        return data

    def changes(self, cursor: str | None) -> ChangeBatch:
        state = self._decode_cursor(cursor)
        store = self.store
        if (
            state is None
            or state.get("e") != store.epoch
            or state.get("g") != store.generation
        ):
            if state is not None:
                logger.info(
                    "Cursor of drive %s does not match the local tree, full listing",
                    self.drive_id,
                )
            return self._page(None, full=True)
        try:
            return self._page(state["l"], full=bool(state.get("f")))
        except ResyncRequired:
            logger.info(
                "Delta link of drive %s expired (410), full listing",
                self.drive_id,
            )
            return self._page(None, full=True)

    def _page(self, link: str | None, *, full: bool) -> ChangeBatch:
        start_over = link is None
        url = link or self._drive_url("/root/delta")
        body = self.client.get_json(url)
        next_link = body.get("@odata.nextLink")
        delta_link = body.get("@odata.deltaLink")
        if not next_link and not delta_link:
            msg = "Graph delta response without nextLink or deltaLink"
            raise SourceUnavailable(msg)
        store = self.store
        store.begin()
        try:
            if start_over:
                store.clear(uuid.uuid4().hex)
            events = self._apply(body.get("value", []))
            generation = store.commit(complete=True if delta_link else None)
        except BaseException:
            store.rollback()
            raise
        has_more = bool(next_link)
        cursor = json.dumps(
            {
                "v": CURSOR_VERSION,
                "d": self.drive_id,
                "e": store.epoch,
                "g": generation,
                "l": next_link or delta_link,
                "f": full and has_more,
            },
            separators=(",", ":"),
        )
        return ChangeBatch(
            events=events,
            cursor=cursor,
            reset=full,
            has_more=has_more,
            # a page of a full listing that an earlier run started
            resumed=full and not start_over,
        )

    def _apply(self, entries: list[dict[str, Any]]) -> list[ChangeEvent]:
        """Apply one delta page to the tree and derive file events."""
        store = self.store
        before = PathResolver(store)
        known = store.get_many(e["id"] for e in entries if "id" in e)
        # 1. old state of every file this page can affect
        old: dict[str, tuple[str | None, Node]] = {}
        order: dict[str, None] = {}  # ordered set of affected file IDs

        def capture(node: Node) -> None:
            if node.id not in old:
                old[node.id] = (before.path(node.id), node)
                order[node.id] = None

        for entry in entries:
            node = known.get(entry.get("id", ""))
            if node is None:
                continue
            if not node.is_folder:
                capture(node)
                continue
            parent = (entry.get("parentReference") or {}).get("id")
            relocated = "deleted" in entry or (
                not node.is_root
                and (entry.get("name") != node.name or parent != node.parent_id)
            )
            if relocated:
                for child in store.descendants(node.id):
                    if not child.is_folder:
                        capture(child)
        # 2. apply the page
        new_folders: list[str] = []
        for entry in entries:
            item_id = entry.get("id")
            if not item_id:
                continue
            if "deleted" in entry:
                node = known.get(item_id) or store.get(item_id)
                if node is not None:
                    if node.is_folder:
                        store.remove(d.id for d in store.descendants(node.id))
                    store.remove([item_id])
                continue
            node = node_from_entry(entry)
            if node is None:
                continue
            if node.is_folder and item_id not in known:
                new_folders.append(item_id)
            store.put(node)
            if not node.is_folder:
                order.setdefault(item_id, None)
        # files that waited for a folder that arrived only now
        for folder_id in new_folders:
            for child in store.descendants(folder_id):
                if not child.is_folder:
                    order.setdefault(child.id, None)
        # 3. compare
        after = PathResolver(store)
        events: list[ChangeEvent] = []
        for file_id in order:
            old_path, old_node = old.get(file_id, (None, None))
            old_rel = self._relative(old_path)
            new_node = store.get(file_id)
            new_rel = self._relative(after.path(file_id)) if new_node else None
            if new_node is None or new_rel is None:
                if old_rel is not None and old_node is not None:
                    events.append(
                        ChangeEvent(ChangeType.DELETED, self._item(old_node, old_rel)),
                    )
                continue
            item = self._item(new_node, new_rel)
            if old_rel is None or old_node is None:
                events.append(ChangeEvent(ChangeType.CREATED, item))
                continue
            if old_rel != new_rel:
                events.append(ChangeEvent(ChangeType.MOVED, item, old_path=old_rel))
                if content_changed(old_node, new_node):
                    events.append(ChangeEvent(ChangeType.MODIFIED, item))
            elif content_changed(old_node, new_node):
                events.append(ChangeEvent(ChangeType.MODIFIED, item))
        return events

    # ------------------------------------------------------------------
    # preview
    # ------------------------------------------------------------------

    def known_paths(self, limit: int | None = None) -> KnownPaths | None:
        """File paths of the local tree mirror, without any Graph call.

        ``None`` before the first sync of a saved drive stored anything.
        """
        if not getattr(self.drive, "pk", None):
            return None
        if not self._store_file().exists():
            return None
        store = self.store
        if store.root() is None:
            return None
        return KnownPaths(
            paths=self._store_paths(store, limit),
            complete=store.complete,
        )

    def _store_paths(self, store: TreeStore, limit: int | None) -> Iterator[str]:
        resolver = PathResolver(store)
        count = 0
        for node in store.files():
            rel = self._relative(resolver.path(node.id))
            if rel is None:
                continue
            yield rel
            count += 1
            if limit is not None and count >= limit:
                return

    def list_paths(self, limit: int | None = None) -> Iterator[str]:
        """All file paths via a fresh delta listing; nothing is stored."""
        folders: dict[str, tuple[str | None, str]] = {}
        root_id: str | None = None
        pending: list[tuple[str | None, str]] = []
        count = 0

        def resolve(parent_id: str | None, name: str) -> str | None:
            parts = [name]
            current = parent_id
            for _step in range(10000):
                if current is None:
                    return None
                if current == root_id:
                    return "/" + "/".join(reversed(parts))
                entry = folders.get(current)
                if entry is None:
                    return None
                parts.append(entry[1])
                current = entry[0]
            return None  # pragma: no cover

        def emit(parent_id: str | None, name: str) -> str | None:
            rel = self._relative(resolve(parent_id, name))
            return rel

        for entry in self.client.paginate(self._drive_url("/root/delta")):
            if "deleted" in entry:
                continue
            node = node_from_entry(entry)
            if node is None:
                continue
            if node.is_root:
                root_id = node.id
            elif node.is_folder:
                folders[node.id] = (node.parent_id, node.name)
            else:
                rel = emit(node.parent_id, node.name)
                if rel is None:
                    pending.append((node.parent_id, node.name))
                    continue
                yield rel
                count += 1
                if limit is not None and count >= limit:
                    return
        for parent_id, name in pending:
            rel = emit(parent_id, name)
            if rel is not None:
                yield rel
                count += 1
                if limit is not None and count >= limit:
                    return

    # ------------------------------------------------------------------
    # content
    # ------------------------------------------------------------------

    def _metadata(self, item: SourceItem) -> dict[str, Any]:
        data = self.client.get_json(
            self._drive_url(f"/items/{quote(item.external_id, safe='')}"),
        )
        if "deleted" in data or "file" not in data:
            raise ItemNotFound(item.path)
        return data

    def _download_url(self, item: SourceItem) -> str:
        data = self._metadata(item)
        url = data.get("@microsoft.graph.downloadUrl")
        if url:
            return url
        response = self.client.request(
            "GET",
            self._drive_url(f"/items/{quote(item.external_id, safe='')}/content"),
        )
        location = response.headers.get("Location")
        if not location:
            msg = "Graph returned no download URL"
            raise SourceUnavailable(msg)
        return location

    def open_stream(self, item: SourceItem) -> BinaryIO:
        data = self._metadata(item)
        url = data.get("@microsoft.graph.downloadUrl") or self._download_url(item)
        hashes = (data.get("file") or {}).get("hashes") or {}
        return open_download(
            self.client,
            url,
            size=data.get("size"),
            quickxor=hashes.get("quickXorHash"),
            refresh_url=lambda: self._download_url(item),
        )

    def open_range(
        self,
        item: SourceItem,
        start: int,
        end: int | None = None,
    ) -> BinaryIO:
        """Stream bytes ``start``..``end`` (inclusive) of a file, e.g. to
        answer HTTP range requests of downloads without fetching it all."""
        if start < 0 or (end is not None and end < start):
            msg = f"Invalid range {start}-{end}"
            raise ValueError(msg)
        return open_download(
            self.client,
            self._download_url(item),
            start=start,
            end=end,
            refresh_url=lambda: self._download_url(item),
        )

    def exists(self, item: SourceItem) -> bool:
        response = self.client.request(
            "GET",
            self._drive_url(f"/items/{quote(item.external_id, safe='')}"),
            not_found_ok=True,
        )
        if response.status_code == 404:
            return False
        data = response.json()
        if "deleted" in data or "file" not in data:
            return False
        if self.root_path == "/":
            return True
        return self._relative(path_from_parent_reference(data)) is not None

    # ------------------------------------------------------------------
    # writing, only as far as the mode allows
    # ------------------------------------------------------------------

    def can_upload(self) -> bool:
        return super().can_upload() and not self.needs_sign_in()

    def needs_sign_in(self) -> bool:
        return self.accepts_files and not oauth.may_write(self.drive.account)

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        """Create a **new** file ``name`` in ``folder`` (source path).

        Raises ``NameTaken`` if there is a file with that name; it stays
        untouched. Needs a mode that accepts files and write permissions.
        """
        if not self.accepts_files:
            msg = "This source is read only."
            raise UploadNotSupported(msg)
        if self.needs_sign_in():
            msg = "Sign in to the Microsoft account again to allow writing."
            raise UploadNotSupported(msg)
        checked_name(name)
        folder = normalize_path(folder or "/")
        relative = folder.rstrip("/") + "/" + name
        target = normalize_path(self.root_path.rstrip("/") + relative)
        data = upload_file(self.client, self.drive_id, target, file)
        node = node_from_entry(data)
        full = path_from_parent_reference(data)
        rel = self._relative(full) if full else None
        if node is None or rel is None:
            # Graph returned no usable path; fall back to the requested folder
            rel = folder.rstrip("/") + "/" + data.get("name", name)
            node = node or Node(
                id=data["id"],
                parent_id=None,
                name=name,
                is_folder=False,
            )
        logger.info("Uploaded new file %s to drive %s", rel, self.drive_id)
        return self._item(node, rel)

    def _full(self, path: str) -> str:
        """Drive path of a source path."""
        return normalize_path(self.root_path.rstrip("/") + normalize_path(path))

    def _item_from(self, data: dict[str, Any]) -> SourceItem | None:
        """The file described by a Graph item, ``None`` if it is not a file in
        this source."""
        if "deleted" in data or "file" not in data:
            return None
        node = node_from_entry(data)
        path = self._relative(path_from_parent_reference(data))
        return self._item(node, path) if node is not None and path else None

    def stat(self, item: SourceItem) -> SourceItem:
        found = self._item_from(self._metadata(item))
        if found is None:
            raise ItemNotFound(item.path)
        return found

    def stat_path(self, path: str) -> SourceItem | None:
        data = moving.find(self.client, self.drive_id, self._full(path))
        return self._item_from(data) if data is not None else None

    def list_folder(self, folder: str) -> list[SourceItem]:
        entries = moving.children(self.client, self.drive_id, self._full(folder))
        found = []
        try:
            for entry in entries:
                node = node_from_entry(entry)
                if node is not None and not node.is_folder:
                    path = normalize_path(f"{folder}/{node.name}")
                    found.append(self._item(node, path))
        except ItemNotFound:
            return []
        return found

    def move(self, item: SourceItem, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        checked_name(name)
        folder = normalize_path(folder)
        if folder == item.parent:
            data = self._move(item, name, None)
        else:
            with moving.existing_folder(
                self.client,
                self.drive_id,
                self._full(folder),
            ) as parent_id:
                data = self._move(item, name, parent_id)
        moved = self._item_from(data)
        if moved is None:
            # the answer has no usable path: the request says where it is now
            moved = dataclasses.replace(
                item,
                path=normalize_path(f"{folder}/{name}"),
                etag=data.get("eTag"),
                ctag=data.get("cTag") or item.ctag,
            )
        logger.info("Moved %s to %s in %s", item.path, moved.path, self.drive_id)
        return moved

    def _move(
        self,
        item: SourceItem,
        name: str,
        parent_id: str | None,
    ) -> dict[str, Any]:
        return moving.move_item(
            self.client,
            self.drive_id,
            item.external_id,
            etag=item.etag or "",
            name=name,
            parent_id=parent_id,
        )

    def move_directly(
        self,
        item: SourceItem,
        target: SourceAdapter,
        folder: str,
        name: str,
    ) -> SourceItem | None:
        """Between two sources that are folders of the same drive.

        Graph can't move files to another drive.
        """
        if not isinstance(target, OneDriveAdapter) or target.drive_id != self.drive_id:
            return None
        self._check_may_move()
        if not target.accepts_files:
            raise OperationRefused("The mode of the target does not allow new files.")
        checked_name(name)
        with moving.existing_folder(
            self.client,
            self.drive_id,
            target._full(folder),
        ) as parent_id:
            data = self._move(item, name, parent_id)
        moved = target._item_from(data)
        if moved is None:
            moved = dataclasses.replace(
                item,
                path=normalize_path(f"{normalize_path(folder)}/{name}"),
                etag=data.get("eTag"),
                ctag=data.get("cTag") or item.ctag,
            )
        logger.info("Moved %s to %s in %s", item.path, moved.path, self.drive_id)
        return moved

    def delete(
        self,
        item: SourceItem,
        *,
        reason: Removal = Removal.MOVED,
    ) -> RemovedFile:
        """Into Microsoft's recycle bin."""
        self._check_may_remove(reason)
        self._remove(item)
        return self.find_removed(item)

    def find_removed(self, item: SourceItem) -> RemovedFile:
        # The file keeps its ID there.
        return RemovedFile(
            place=RemovedTo.RECYCLE_BIN,
            external_id=item.external_id,
            size=item.size,
        )

    def restore(self, removed: RemovedFile, folder: str, name: str) -> SourceItem:
        """Only for a personal OneDrive; Graph offers nothing else."""
        self._check_may_move()
        if self.drive.account.kind != "personal":
            raise RestoreByHand(removed.external_id)
        checked_name(name)
        folder = normalize_path(folder)
        path = normalize_path(f"{folder}/{name}")
        # Graph does not say what happens if the name is taken, so look first.
        if self.stat_path(path) is not None:
            raise NameTaken(path)
        with moving.existing_folder(
            self.client,
            self.drive_id,
            self._full(folder),
        ) as parent_id:
            moving.restore_item(
                self.client,
                removed.external_id,
                name=name,
                parent_id=parent_id,
            )
        restored = self.stat(SourceItem(external_id=removed.external_id, path=path))
        logger.info("Restored %s in %s", restored.path, self.drive_id)
        return restored

    def discard_upload(self, item: SourceItem) -> None:
        if not self.accepts_files:
            raise OperationRefused("This source is read only.")
        self._remove(item)

    def _remove(self, item: SourceItem) -> None:
        moving.delete_item(
            self.client,
            self.drive_id,
            item.external_id,
            etag=item.etag or "",
        )
        logger.info("Removed %s from %s", item.path, self.drive_id)

    # ------------------------------------------------------------------
    # links and path rules
    # ------------------------------------------------------------------

    def web_url(self, item: SourceItem) -> str | None:
        if item.extra.get("web_url"):
            return item.extra["web_url"]
        if item.external_id:
            try:
                node = self.store.get(item.external_id)
            except Exception:  # pragma: no cover - store unreadable
                node = None
            if node is not None and node.web_url:
                return node.web_url
        base = self.drive_web_url.rstrip("/")
        if not base or not urlsplit(base).path.strip("/"):
            return None  # personal OneDrive: web URLs are not path based
        full = normalize_path(self.root_path.rstrip("/") + item.path)
        return base + quote(full)

    def native_to_source_path(self, native: str) -> str | None:
        """Translate an OneDrive for Business / SharePoint web URL.

        Understands file and folder URLs below the drive's web URL
        (``https://contoso.sharepoint.com/sites/HR/Shared%20Documents/A/b.pdf``)
        and folder views with an ``id`` parameter (``.../AllItems.aspx?id=``,
        ``.../onedrive.aspx?id=``). Returns ``None`` for anything else
        (including personal OneDrive URLs, which are not path based).
        """
        if not native.lower().startswith(("https://", "http://")):
            return None
        base = urlsplit(self.drive_web_url)
        base_path = unquote(base.path).rstrip("/")
        if not base.hostname or not base_path:
            return None
        url = urlsplit(native)
        if (url.hostname or "").casefold() != base.hostname.casefold():
            return None
        path = unquote(url.path)
        ids = parse_qs(url.query).get("id")
        if ids and ids[0].startswith("/"):
            path = ids[0]
        path = path.rstrip("/") or "/"
        folded, base_folded = path.casefold(), base_path.casefold()
        if folded == base_folded:
            relative = "/"
        elif folded.startswith(base_folded + "/"):
            relative = path[len(base_path) :]
        else:
            msg = f"{native} is outside the library {self.drive_web_url}"
            raise ValueError(msg)
        if self.root_path == "/":
            return relative
        root = self.root_path.casefold()
        if relative.casefold() == root:
            return "/"
        if relative.casefold().startswith(root + "/"):
            return relative[len(self.root_path) :]
        msg = f"{native} is outside the root folder {self.root_path}"
        raise ValueError(msg)

    # ------------------------------------------------------------------
    # connecting accounts (sources.connect)
    # ------------------------------------------------------------------

    @classmethod
    def start_auth(
        cls,
        *,
        redirect_uri: str,
        state: str,
        kind: str | None = None,
        write: bool = False,
    ) -> AuthStart:
        from sources.connect import AuthStart

        started = oauth.start(
            redirect_uri=redirect_uri,
            state=state,
            kind=kind,
            write=write,
        )
        return AuthStart(
            authorize_url=started.authorize_url,
            session_data=started.session_data,
        )

    @classmethod
    def finish_auth(
        cls,
        *,
        redirect_uri: str,
        params: dict[str, str],
        session_data: dict[str, Any],
    ) -> AccountInfo:
        from sources.connect import AccountInfo

        info = oauth.finish(
            redirect_uri=redirect_uri,
            params=params,
            session_data=session_data,
        )
        return AccountInfo(
            name=info.name,
            kind=info.kind,
            tenant_id=info.tenant_id,
            username=info.username,
            credentials=info.credentials,
        )

    @classmethod
    def admin_consent_url(
        cls,
        *,
        redirect_uri: str,
        state: str,
        tenant: str,
        write: bool = False,
    ) -> str:
        return oauth.admin_consent_url(
            redirect_uri=redirect_uri,
            state=state,
            tenant=tenant,
            write=write,
        )

    @classmethod
    def list_available_drives(
        cls,
        account: Any,
        *,
        search: str | None = None,
    ) -> list[AvailableDrive]:
        from sources.connect import AvailableDrive

        with GraphClient(account) as client:
            drives = discovery.list_drives(client, search=search)
        return [
            AvailableDrive(
                external_id=d.external_id,
                name=d.name,
                kind=d.kind,
                web_url=d.web_url,
                site_name=d.site_name,
            )
            for d in drives
        ]

    @classmethod
    def list_folders(
        cls,
        account: Any,
        drive_external_id: str,
        path: str = "/",
    ) -> list[FolderEntry]:
        from sources.connect import FolderEntry

        with GraphClient(account) as client:
            folders = discovery.list_folders(client, drive_external_id, path)
        return [FolderEntry(name=f.name, path=f.path) for f in folders]
