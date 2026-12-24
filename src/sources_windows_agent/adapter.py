"""The ``windows_agent`` source adapter (#86, #88, #92).

One adapter instance serves one drive, i.e. one enabled share of one paired
PC. Every call becomes a protocol request over the agent's WebSocket (see
:mod:`~sources_windows_agent.bridge`); the adapter keeps no state of its own.

* ``changes(None)`` and a ``reset`` answer → paged ``list``; the cursor of
  the last page marks the state at the start of the listing.
* ``changes(cursor)`` → paged ``changes`` (``has_more``).
* ``open_stream``/``fetch`` → ``download`` with size and SHA-256 checks;
  ``exists`` → ``stat``.
* ``upload`` → the ``upload`` flow into the share; ``move``, ``delete``,
  ``restore``, ``purge`` and ``list_folder`` → the requests of the same name,
  ``find_removed`` → ``find_deleted``. The mode the user selected for the folder
  on the PC decides, and the agent checks it again.
* Deleted files go to the recycle bin of Windows or, on drives without one, to
  the trash folder of the PC, which is set in the agent.
* Agents that do not report a mode yet only accept uploads and pick another
  name themselves if one is taken (:data:`OLD_AGENT`). Agents without the
  feature ``delete`` only delete a file to complete a move (:data:`MOVE_AGENT`).
* External IDs are the NTFS file IDs (stable across moves and renames),
  ``path:<path>`` on file systems without them.

While the PC is off every call raises
:class:`~sources.exceptions.SourceUnavailable` (subclass :class:`AgentOffline`):
the sync run is skipped without inferring deletions, downloads answer 503
and the index, OCR text, thumbnails and archive versions stay available.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import logging
import posixpath
import shutil
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO

from django.utils.translation import gettext_lazy as _

from sources import conf as sources_conf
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
from sources.exceptions import ItemNotFound
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.exceptions import PreviewNotSupported
from sources.exceptions import RestoreByHand
from sources.exceptions import SourceOffline
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported
from sources_windows_agent import bridge
from sources_windows_agent import presence
from sources_windows_agent import protocol
from sources_windows_agent.conf import ADAPTER_TYPE
from sources_windows_agent.paths import windows_to_source_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sources_windows_agent.models import AgentShare

logger = logging.getLogger("paperless.sources.windows_agent")

#: Items per ``list``/``changes`` page.
PAGE_SIZE = 1000
#: Prefix of cursors that continue a paged listing.
LIST_CURSOR = "list:"


class AgentOffline(SourceOffline):
    """The PC is switched off or its agent is not connected."""


def _parse_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def to_item(raw: dict[str, Any]) -> SourceItem:
    """A protocol ``Item`` as ``SourceItem``."""
    path = normalize_path(unicodedata.normalize("NFC", str(raw.get("path") or "")))
    file_id = raw.get("file_id")
    size = raw.get("size")
    modified = raw.get("modified")
    sha256 = raw.get("sha256") or None
    return SourceItem(
        external_id=str(file_id) if file_id else f"path:{path}",
        path=path,
        size=size if isinstance(size, int) else None,
        etag=f"{size}-{modified}" if size is not None and modified else None,
        ctag=sha256,
        sha256=sha256.lower() if isinstance(sha256, str) else None,
        source_hash=raw.get("quick_xor_hash") or None,
        modified=_parse_time(modified),
        extra={"file_id": file_id, "attributes": raw.get("attributes") or []},
    )


def to_event(raw: dict[str, Any]) -> ChangeEvent:
    kind = raw.get("kind")
    item = to_item(raw.get("item") or {})
    if kind == "moved":
        old = raw.get("old_path")
        return ChangeEvent(
            ChangeType.MOVED,
            item,
            old_path=normalize_path(unicodedata.normalize("NFC", old)) if old else None,
        )
    try:
        return ChangeEvent(ChangeType(kind), item)
    except ValueError:
        msg = f"Unknown change kind {kind!r}"
        raise bridge.AgentError(protocol.INVALID_REQUEST, msg) from None


CURRENT_AGENT = Capabilities(
    stable_ids=True,
    push_notifications=True,
    upload=True,
    move=True,
    delete=True,
    streaming=True,
    # only for enabled shares: the agent serves no others (#154)
    preview=True,
    # set per folder in the agent, see services.update_shares
    external_mode=True,
)
#: An agent that does not delete files of documents (#194).
MOVE_AGENT = dataclasses.replace(CURRENT_AGENT, delete=False)
#: An agent that does not know modes (#192).
OLD_AGENT = dataclasses.replace(MOVE_AGENT, move=False, renames_uploads=True)

REASONS = {
    Removal.MOVED: protocol.REASON_MOVED,
    Removal.IDENTICAL: protocol.REASON_IDENTICAL,
    Removal.DOCUMENT: protocol.REASON_DOCUMENT,
}


class _AgentCapabilities:
    """On the class what a current agent can do, on an adapter what the agent
    of its PC can do."""

    def __get__(
        self,
        adapter: WindowsAgentAdapter | None,
        owner: type[WindowsAgentAdapter],
    ) -> Capabilities:
        if adapter is None or adapter.share is None:
            return CURRENT_AGENT
        if not adapter.share.mode:
            return OLD_AGENT
        if not adapter.share.device.can_delete:
            return MOVE_AGENT
        return dataclasses.replace(
            CURRENT_AGENT,
            recycle_bin=adapter.share.recycle_bin is True,
        )


class WindowsAgentAdapter(SourceAdapter):
    type_key = ADAPTER_TYPE
    display_name = _("Windows PC")
    capabilities = _AgentCapabilities()  # type: ignore[assignment]

    def __init__(self, drive: Any) -> None:
        super().__init__(drive)
        self._share: AgentShare | None = getattr(drive, "_agent_share", None)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    @property
    def share(self) -> AgentShare | None:
        if self._share is None:
            from sources_windows_agent.services import share_for_drive
            from sources_windows_agent.services import share_for_unsaved_drive

            if getattr(self.drive, "pk", None) is None:
                # rule validation, preview and path test before enabling
                self._share = share_for_unsaved_drive(self.drive)
            else:
                self._share = share_for_drive(self.drive)
        return self._share

    def _target(self) -> tuple[int, str]:
        """``(device pk, share id)``; raises if the share is gone or offline."""
        share = self.share
        if share is None:
            msg = "This drive belongs to no shared folder"
            raise SourceUnavailable(msg)
        if share.device.is_revoked:
            msg = "The PC was removed"
            raise SourceUnavailable(msg)
        if not presence.is_online(share.device_id):
            msg = f"The PC {share.device} is offline"
            raise AgentOffline(msg)
        return share.device_id, share.share_id

    def _request(
        self,
        type_: str,
        body: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        device_pk, share_id = self._target()
        try:
            return bridge.request(
                device_pk,
                type_,
                {"share_id": share_id, **body},
                **kwargs,
            )
        except SourceUnavailable as exc:
            if not presence.is_online(device_pk):
                raise AgentOffline(str(exc)) from exc
            raise

    # ------------------------------------------------------------------
    # changes
    # ------------------------------------------------------------------

    def changes(self, cursor: str | None) -> ChangeBatch:
        if cursor is None:
            return self._list_page(None)
        if cursor.startswith(LIST_CURSOR):
            return self._list_page(cursor[len(LIST_CURSOR) :])
        body = self._request(
            protocol.CHANGES,
            {"cursor": cursor, "limit": PAGE_SIZE},
        )
        if body.get("reset"):
            logger.info(
                "Agent cannot serve the cursor of %s, listing again",
                self.drive,
            )
            return self._list_page(None)
        events = [to_event(raw) for raw in body.get("changes") or []]
        return ChangeBatch(
            events=events,
            cursor=body.get("cursor") or cursor,
            has_more=bool(body.get("has_more")),
        )

    def _list_page(self, page_token: str | None) -> ChangeBatch:
        body = self._request(
            protocol.LIST,
            {"page_token": page_token, "page_size": PAGE_SIZE},
        )
        events = [
            ChangeEvent(ChangeType.CREATED, to_item(raw))
            for raw in body.get("items") or []
        ]
        next_token = body.get("page_token")
        # a page token continues a listing an earlier run may have started
        resumed = page_token is not None
        if next_token:
            return ChangeBatch(
                events=events,
                cursor=LIST_CURSOR + str(next_token),
                reset=True,
                has_more=True,
                resumed=resumed,
            )
        cursor = body.get("cursor")
        if not cursor:
            msg = "The last list page has no cursor"
            raise bridge.AgentError(protocol.INVALID_REQUEST, msg)
        return ChangeBatch(events=events, cursor=cursor, reset=True, resumed=resumed)

    # ------------------------------------------------------------------
    # preview
    # ------------------------------------------------------------------

    def list_paths(self, limit: int | None = None) -> Iterator[str]:
        """File paths via a paged ``list`` (read-only on the agent).

        The agent answers only for enabled shares, so a share that was never
        enabled (or is disabled) raises
        :class:`~sources.exceptions.PreviewNotSupported`.
        """
        from sources_windows_agent.models import AgentShare

        share = self.share
        if share is None or share.state != AgentShare.State.ENABLED:
            raise PreviewNotSupported(self.type_key)
        count = 0
        page_token: str | None = None
        while True:
            body = self._request(
                protocol.LIST,
                {"page_token": page_token, "page_size": PAGE_SIZE},
            )
            for raw in body.get("items") or []:
                yield to_item(raw).path
                count += 1
                if limit is not None and count >= limit:
                    return
            page_token = body.get("page_token") or None
            if page_token is None:
                return

    # ------------------------------------------------------------------
    # content
    # ------------------------------------------------------------------

    def _file_id(self, item: SourceItem) -> str | None:
        return None if item.external_id.startswith("path:") else item.external_id

    def open_stream(self, item: SourceItem) -> BinaryIO:
        """Stream the file. A file that changes while it is read raises
        :class:`~sources_windows_agent.bridge.StreamChanged` from ``read``."""
        device_pk, share_id = self._target()
        body = {
            "share_id": share_id,
            "path": item.path,
            "file_id": self._file_id(item),
            "range": None,
        }
        try:
            return bridge.download(device_pk, body)
        except SourceUnavailable as exc:
            if not presence.is_online(device_pk):
                raise AgentOffline(str(exc)) from exc
            raise

    @contextmanager
    def fetch(self, item: SourceItem) -> Iterator[Path]:
        """Temporary copy below ``PAPERLESS_SOURCES_TMP_DIR``, removed on exit.

        A file that changed while it was read is fetched once more before
        the error is raised.
        """
        base = sources_conf.tmp_dir()
        base.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="fetch-", dir=base))
        try:
            target = workdir / (item.name or "original")
            for attempt in (1, 2):
                try:
                    with self.open_stream(item) as stream, target.open("wb") as out:
                        shutil.copyfileobj(stream, out, length=1024 * 1024)
                    break
                except bridge.StreamChanged:
                    if attempt == 2:
                        raise
                    logger.info(
                        "%s changed while it was read, fetching again",
                        item.path,
                    )
            yield target
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def exists(self, item: SourceItem) -> bool:
        return self._stat(item.path, self._file_id(item)) is not None

    def _stat(self, path: str, file_id: str | None) -> SourceItem | None:
        body = self._request(protocol.STAT, {"path": path, "file_id": file_id})
        raw = body.get("item")
        return to_item(raw) if body.get("exists") and raw else None

    def stat(self, item: SourceItem) -> SourceItem:
        current = self._stat(item.path, self._file_id(item))
        if current is None:
            raise ItemNotFound(item.path)
        return current

    def stat_path(self, path: str) -> SourceItem | None:
        return self._stat(normalize_path(path), None)

    def list_folder(self, folder: str) -> list[SourceItem]:
        items: list[SourceItem] = []
        page_token: str | None = None
        while True:
            body = self._request(
                protocol.LIST_FOLDER,
                {
                    "folder": normalize_path(folder),
                    "page_token": page_token,
                    "page_size": PAGE_SIZE,
                },
            )
            items.extend(to_item(raw) for raw in body.get("items") or [])
            page_token = body.get("page_token") or None
            if page_token is None:
                return items

    # ------------------------------------------------------------------
    # moving and removing (#192, #194)
    # ------------------------------------------------------------------

    def _change(
        self,
        type_: str,
        item: SourceItem,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """A request that changes ``item``, if it is still the same file."""
        if item.size is None or item.modified is None:
            msg = f"The state of {item.path} is not known"
            raise FileChanged(msg)
        return self._request(
            type_,
            {
                "path": item.path,
                "file_id": self._file_id(item),
                "size": item.size,
                "modified": item.modified.isoformat(),
                **body,
            },
            error=bridge.map_move_error,
        )

    def move(self, item: SourceItem, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        return self._move(item, folder, name)

    def _move(
        self,
        item: SourceItem,
        folder: str,
        name: str,
        **body: Any,
    ) -> SourceItem:
        result = self._change(
            protocol.MOVE,
            item,
            {"folder": normalize_path(folder), "name": checked_name(name), **body},
        )
        return to_item(result.get("item") or {})

    def move_directly(
        self,
        item: SourceItem,
        target: SourceAdapter,
        folder: str,
        name: str,
    ) -> SourceItem | None:
        """Between folders of the same PC that are on the same volume."""
        if (
            not isinstance(target, WindowsAgentAdapter)
            or self.share is None
            or target.share is None
            or self.share.device_id != target.share.device_id
        ):
            return None
        self._check_may_move()
        if not target.can_upload():
            msg = "The mode of the target does not allow new files."
            raise OperationRefused(msg)
        try:
            return self._move(
                item,
                folder,
                name,
                target_share_id=target.share.share_id,
            )
        except NotAtomic:
            return None

    def delete(
        self,
        item: SourceItem,
        *,
        reason: Removal = Removal.MOVED,
    ) -> RemovedFile:
        if not self.capabilities.delete:
            if reason == Removal.DOCUMENT:
                raise OperationRefused(self.type_key)
            reason = Removal.MOVED
        self._check_may_remove(reason)
        return self._removed(
            item,
            self._change(protocol.DELETE, item, {"reason": REASONS[reason]}),
        )

    @staticmethod
    def _removed(item: SourceItem, result: dict[str, Any]) -> RemovedFile:
        """``item`` after it was deleted, as the agent finds it again: in the
        recycle bin with the values it had, in the trash folder with new ones."""
        location = result.get("location")
        if location == protocol.RECYCLE_BIN:
            return RemovedFile(
                place=RemovedTo.RECYCLE_BIN,
                external_id=item.external_id,
                path=item.path,
                size=item.size,
                etag=item.etag or "",
            )
        if location == protocol.TRASH_FOLDER:
            trashed = to_item({**result, "path": result.get("trash_path")})
            return RemovedFile(
                place=RemovedTo.TRASH_FOLDER,
                external_id=trashed.external_id,
                path=trashed.path,
                size=trashed.size,
                etag=trashed.etag or "",
            )
        return RemovedFile()

    def find_removed(self, item: SourceItem) -> RemovedFile:
        if not self.capabilities.delete:
            return RemovedFile()
        return self._removed(item, self._change(protocol.FIND_DELETED, item, {}))

    def _change_removed(
        self,
        type_: str,
        removed: RemovedFile,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """A request for a file in the recycle bin or the trash folder."""
        # etag: "<size>-<modified>", see to_item
        modified = _parse_time(removed.etag.partition("-")[2])
        in_trash = removed.place == RemovedTo.TRASH_FOLDER
        file = SourceItem(
            external_id=removed.external_id,
            path=removed.path,
            size=removed.size,
            modified=modified,
        )
        try:
            return self._change(
                type_,
                file,
                {"trash_path": removed.path if in_trash else None, **body},
            )
        except FileChanged as exc:  # not the file that was put there
            raise ItemNotFound(removed.path) from exc

    def restore(self, removed: RemovedFile, folder: str, name: str) -> SourceItem:
        self._check_may_move()
        if removed.place not in {RemovedTo.RECYCLE_BIN, RemovedTo.TRASH_FOLDER}:
            raise ItemNotFound(removed.path)
        if not self.capabilities.delete or (
            removed.place == RemovedTo.RECYCLE_BIN
            and removed.external_id.startswith("path:")
        ):
            raise RestoreByHand(self.type_key)
        folder = normalize_path(folder)
        try:
            result = self._change_removed(
                protocol.RESTORE,
                removed,
                {"folder": folder, "name": checked_name(name)},
            )
        except ItemNotFound:
            # The answer to an earlier attempt was lost while it was running.
            restored = self.stat_path(posixpath.join(folder, name))
            if restored is None or restored.etag != removed.etag:
                raise
            return restored
        return to_item(result.get("item") or {})

    def purge(self, removed: RemovedFile) -> None:
        self._check_may_remove(Removal.DOCUMENT)
        if removed.place != RemovedTo.TRASH_FOLDER:
            return
        try:
            self._change_removed(protocol.PURGE, removed, {})
        except ItemNotFound:
            return

    @property
    def removes_to(self) -> RemovedTo:
        if self.capabilities.recycle_bin:
            return RemovedTo.RECYCLE_BIN
        if self.share is not None and self.share.device.trash_folder:
            return RemovedTo.TRASH_FOLDER
        return RemovedTo.GONE

    def discard_upload(self, item: SourceItem) -> None:
        if not self.can_upload() or not self.capabilities.move:
            raise OperationRefused(self.type_key)
        self._change(protocol.DELETE, item, {"reason": protocol.REASON_UNDO_UPLOAD})

    # ------------------------------------------------------------------
    # upload (#92)
    # ------------------------------------------------------------------

    def can_upload(self) -> bool:
        """New files go only to enabled shares the user allowed on the PC."""
        share = self.share
        if share is None or not super().can_upload():
            return False
        share.refresh_from_db(fields=["mode", "uploads_allowed", "state", "present"])
        return bool(
            share.uploads_allowed
            and share.present
            and share.state == share.State.ENABLED,
        )

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        """Create a **new** file ``name`` in ``folder`` (relative to the share).

        The agent never replaces a file: on a conflict it answers with
        ``NameTaken`` (old agents pick ``name (1).pdf``). Raises
        ``UploadNotSupported`` when the folder does not allow uploads and
        ``SourceUnavailable`` (retry later) when the PC is offline or its disk
        is full.
        """
        if not self.can_upload():
            msg = "Uploads are not allowed for this folder"
            raise UploadNotSupported(msg)
        folder = normalize_path(folder)
        checked_name(name)
        device_pk, share_id = self._target()
        digest = hashlib.sha256()
        with file.open("rb") as handle:
            while block := handle.read(1024 * 1024):
                digest.update(block)
        size = file.stat().st_size
        body = {
            "share_id": share_id,
            "folder": folder,
            "name": name,
            "size": size,
            "sha256": digest.hexdigest(),
            "conflict": "fail",
        }
        try:
            with file.open("rb") as handle:
                result = bridge.upload(device_pk, body, handle)
        except SourceUnavailable as exc:
            if not presence.is_online(device_pk):
                raise AgentOffline(str(exc)) from exc
            raise
        raw = result.get("item") or {}
        if result.get("path") and not raw.get("path"):
            raw = {**raw, "path": result["path"]}
        item = to_item(raw)
        if posixpath.dirname(item.path) != folder.rstrip("/") and folder != "/":
            logger.warning(
                "Agent created the upload at %s, not in %s",
                item.path,
                folder,
            )
        return item

    # ------------------------------------------------------------------
    # health and path rules
    # ------------------------------------------------------------------

    def warnings(self) -> list[str]:
        share = self.share
        if share is not None and not share.present:
            return [str(_("The PC no longer shares this folder."))]
        return []

    def native_to_source_path(self, native: str) -> str | None:
        """``D:\\Documents\\Scans\\**`` → ``/Scans/**`` for a share rooted at
        ``D:\\Documents`` (case-insensitive, also UNC paths)."""
        share = self.share
        return windows_to_source_path(native, share.native_root if share else "")


__all__ = ["AgentOffline", "ItemNotFound", "WindowsAgentAdapter", "to_event", "to_item"]
