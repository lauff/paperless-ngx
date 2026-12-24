"""The ``windows_agent`` source adapter (#86, #88, #92).

One adapter instance serves one drive, i.e. one enabled share of one paired
PC. Every call becomes a protocol request over the agent's WebSocket (see
:mod:`~sources_windows_agent.bridge`); the adapter keeps no state of its own.

* ``changes(None)`` and a ``reset`` answer → paged ``list``; the cursor of
  the last page marks the state at the start of the listing.
* ``changes(cursor)`` → paged ``changes`` (``has_more``).
* ``open_stream``/``fetch`` → ``download`` with size and SHA-256 checks;
  ``exists`` → ``stat``.
* ``upload`` → the ``upload`` flow into the share (only if the user allowed
  uploads for the folder on the PC); conflicts get a new name on the PC.
* External IDs are the NTFS file IDs (stable across moves and renames),
  ``path:<path>`` on file systems without them.

While the PC is off every call raises
:class:`~sources.exceptions.SourceUnavailable` (subclass :class:`AgentOffline`):
the sync run is skipped without inferring deletions, downloads answer 503
and the index, OCR text, thumbnails and archive versions stay available.
"""

from __future__ import annotations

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
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.adapters import normalize_path
from sources.exceptions import ItemNotFound
from sources.exceptions import PreviewNotSupported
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


class WindowsAgentAdapter(SourceAdapter):
    type_key = ADAPTER_TYPE
    display_name = _("Windows PC")
    capabilities = Capabilities(
        stable_ids=True,
        push_notifications=True,
        upload=True,
        renames_uploads=True,
        streaming=True,
        # only for enabled shares: the agent serves no others (#154)
        preview=True,
        # set per folder in the agent, see services.update_shares
        external_mode=True,
    )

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

    def _request(self, type_: str, body: dict[str, Any]) -> dict[str, Any]:
        device_pk, share_id = self._target()
        try:
            return bridge.request(device_pk, type_, {"share_id": share_id, **body})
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
        body = self._request(
            protocol.STAT,
            {"path": item.path, "file_id": self._file_id(item)},
        )
        return bool(body.get("exists"))

    # ------------------------------------------------------------------
    # upload (#92)
    # ------------------------------------------------------------------

    def can_upload(self) -> bool:
        """New files go only to enabled shares the user allowed on the PC."""
        share = self.share
        if share is None or not super().can_upload():
            return False
        share.refresh_from_db(fields=["uploads_allowed", "state", "present"])
        return bool(
            share.uploads_allowed
            and share.present
            and share.state == share.State.ENABLED,
        )

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        """Create a **new** file ``name`` in ``folder`` (relative to the share).

        The agent never replaces a file: on a conflict it picks
        ``name (1).pdf``. Raises ``UploadNotSupported`` when the folder does
        not allow uploads and ``SourceUnavailable`` (retry later) when the
        PC is offline or its disk is full.
        """
        if not self.can_upload():
            msg = "Uploads are not allowed for this folder"
            raise UploadNotSupported(msg)
        folder = normalize_path(folder)
        if not name or "/" in name or "\\" in name or name in {".", ".."}:
            msg = f"Invalid file name {name!r}"
            raise ValueError(msg)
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
