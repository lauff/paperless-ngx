"""A simulated Windows agent: the agent side of protocol v1 in Python (#84).

It serves local folders over the agent protocol, so the server can be tested
without Windows, and doubles as executable reference for the .NET agent.

Features
--------
* Handshake (``hello``/``welcome``/``shares_state``), heartbeats,
  ``changes_available``, token rotation (``rotate_token`` → ``rotate_ack``).
* A journal per share with cursors ``j:<epoch>.<seq>``. The folder is
  rescanned before each ``list``/``changes``/``stat``; files are identified by
  ``<st_dev>:<st_ino>`` so renames and moves keep their ``file_id``.
* ``list`` (paged; the cursor marks the state at the *start* of the
  listing), ``changes`` (paged, ``reset`` for unknown or truncated cursors),
  ``stat``, ``download`` (ranges, credit-based flow control, cancel) and
  ``upload`` (temp file created exclusively, renamed without replacing,
  ``name (PPL-1).pdf`` on conflicts or ``name_taken`` with ``conflict: fail``,
  cleaned up on any failure).
* ``list_folder``, ``move`` and ``delete`` within the mode of the share, only
  for a file that is still the one the server knows, never replacing one.
  ``SimAgent.recycled`` and ``SimAgent.deleted`` list the removed files.
* Deleted files go to a recycle bin (``SimShare.recycle_bin``, next to the
  shared folder) or to ``SimAgent.trash_folder``; ``find_deleted``, ``restore``
  and ``purge``. ``can_delete=False`` is an agent from before #194.
* The mode of a share (``SimShare.mode``): ``None`` is an agent that knows no
  modes, ``""`` one that still has to take over the mode of the server.
* Nothing here opens an existing file for writing.

Fault injection (attributes of :class:`SimAgent`)
--------------------------------------------------
``busy_next`` (answer the next N stream requests with ``busy``),
``chunk_delay`` (seconds between chunks), ``chunk_size``,
``change_during_download`` (modify the file after the first chunk, the
download ends with ``changed``), ``drop_after_chunks`` (drop the connection
in the middle of a download), ``paused`` (heartbeat flag),
:meth:`SimAgent.truncate_journal` (old cursors get ``reset``),
:meth:`SimAgent.send_raw` (send anything, e.g. protocol violations),
:meth:`SimAgent.drop` (connection lost without close frame),
``heartbeats`` (``False``: never send heartbeats), ``ignore`` (message types
to leave unanswered).

Use in tests
------------
With Channels' ``WebsocketCommunicator`` (see
``sources_windows_agent.testing.harness``)::

    communicator = WebsocketCommunicator(application, "/ws/sources/agent/",
        headers=[(b"authorization", b"Bearer " + token.encode())],
        subprotocols=["paperless-agent.v1"])
    connected, _ = await communicator.connect()
    agent = SimAgent(CommunicatorTransport(communicator), shares=[...])
    await agent.start()

As a command line tool against a running server (needs the ``websockets``
package)::

    python -m sources_windows_agent.testing.sim_agent \\
        --url wss://paperless.example.com/ws/sources/agent/ --token <token> \\
        --share Docs=/path/to/folder [--mode Docs=move_rename]

or pair first with ``--pair https://paperless.example.com --code ABCD-EFGH``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import os
import shutil
import stat as stat_module
import sys
import unicodedata
import uuid
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any
from typing import Protocol

from sources_windows_agent import protocol

logger = logging.getLogger("paperless.sources.windows_agent.sim")

TEMP_PREFIX = ".paperless-upload-"
TRASH_PREFIX = ".paperless-trash"
#: Each mode includes the ones before.
MODES = ("read_only", "upload_only", "move_rename", "move_rename_delete")


# --------------------------------------------------------------------------
# Transports
# --------------------------------------------------------------------------


class Transport(Protocol):
    close_code: int | None

    async def send_text(self, text: str) -> None: ...

    async def send_bytes(self, data: bytes) -> None: ...

    async def receive(self) -> str | bytes | None:
        """Next frame, or ``None`` once the connection is closed."""

    async def close(self, code: int = 1000) -> None: ...


class CommunicatorTransport:
    """Transport over ``channels.testing.WebsocketCommunicator``."""

    def __init__(self, communicator: Any) -> None:
        self.communicator = communicator
        self.close_code: int | None = None

    async def send_text(self, text: str) -> None:
        await self.communicator.send_to(text_data=text)

    async def send_bytes(self, data: bytes) -> None:
        await self.communicator.send_to(bytes_data=data)

    async def receive(self) -> str | bytes | None:
        if self.close_code is not None:
            return None
        while True:
            try:
                output = await self.communicator.receive_output(timeout=3600)
            except TimeoutError:  # pragma: no cover - nothing for an hour
                continue
            kind = output.get("type")
            if kind == "websocket.close":
                self.close_code = output.get("code") or 1000
                # what a server does when the peer closed: tell the app
                with contextlib.suppress(Exception):
                    await self.communicator.disconnect(code=self.close_code)
                return None
            if kind == "websocket.send":
                if output.get("text") is not None:
                    return output["text"]
                return output.get("bytes") or b""

    async def close(self, code: int = 1000) -> None:
        if self.close_code is None:
            self.close_code = code
            with contextlib.suppress(Exception):
                await self.communicator.disconnect(code=code)


class WebsocketsTransport:  # pragma: no cover - CLI only
    """Transport over the ``websockets`` package (command line use)."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.close_code: int | None = None

    async def send_text(self, text: str) -> None:
        await self.connection.send(text)

    async def send_bytes(self, data: bytes) -> None:
        await self.connection.send(data)

    async def receive(self) -> str | bytes | None:
        try:
            return await self.connection.recv()
        except Exception:
            self.close_code = getattr(self.connection, "close_code", None) or 1006
            return None

    async def close(self, code: int = 1000) -> None:
        self.close_code = code
        await self.connection.close(code)


# --------------------------------------------------------------------------
# Shares and journal
# --------------------------------------------------------------------------


@dataclass
class SimShare:
    share_id: str
    root: Path
    name: str = ""
    #: The setting of agents without modes.
    uploads_allowed: bool = False
    mode: str | None = None
    #: Files can only be moved between shares with the same volume.
    volume: str = "D"
    #: Whether Windows has a recycle bin on the drive.
    recycle_bin: bool = True
    native_root: str = ""
    #: False: report ``file_id: null`` (file systems without stable IDs).
    stable_ids: bool = True
    # journal state
    epoch: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    seq: int = 0
    truncated_before: int = 0
    journal: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    index: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: inode -> generation; bumped when a file is deleted, so a new file that
    #: reuses the inode gets a new ID (like the sequence number in NTFS IDs).
    generations: dict[int, int] = field(default_factory=dict)
    #: inodes of files in the recycle bin or the trash folder: they keep their ID
    kept: set[int] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.name = self.name or self.root.name
        self.native_root = self.native_root or str(self.root)

    def allows(self, mode: str) -> bool:
        current = self.mode or ("upload_only" if self.uploads_allowed else "read_only")
        return MODES.index(current) >= MODES.index(mode)

    def take_over(self, server_mode: Any) -> bool:
        """Once after the update: the lower of the old setting and the mode the
        server knows."""
        if self.mode != "" or server_mode not in MODES:
            return False
        setting = "upload_only" if self.uploads_allowed else "read_only"
        self.mode = min(server_mode, setting, key=MODES.index)
        return True

    def describe(self) -> dict[str, Any]:
        described = {
            "share_id": self.share_id,
            "name": self.name,
            "native_root": self.native_root,
            "file_system": "NTFS",
            "uploads_allowed": self.allows("upload_only"),
        }
        if self.mode:
            described["mode"] = self.mode
            described["recycle_bin"] = self.recycle_bin
        return described

    @property
    def cursor(self) -> str:
        return f"j:{self.epoch}.{self.seq}"

    def resolve(self, path: str) -> Path | None:
        """Native path of ``path`` inside the share, or ``None`` if outside."""
        if not isinstance(path, str) or not path.startswith("/"):
            return None
        parts = [p for p in path.split("/") if p not in {"", "."}]
        if any(p == ".." or ":" in p or "\\" in p for p in parts):
            return None
        candidate = self.root.joinpath(*parts)
        try:
            candidate.resolve().relative_to(self.root.resolve())
        except ValueError:
            return None
        return candidate

    def item_for(self, native: Path) -> dict[str, Any] | None:
        try:
            st = native.lstat()
        except OSError:
            return None
        if not stat_module.S_ISREG(st.st_mode):
            return None
        rel = "/" + native.relative_to(self.root).as_posix()
        rel = unicodedata.normalize("NFC", rel)
        known = self.index.get(rel)
        stamp = (st.st_size, st.st_mtime_ns, st.st_ino)
        if known and known.get("_stamp") == stamp:
            return known
        hasher = hashlib.sha256()
        with native.open("rb") as handle:
            while block := handle.read(1024 * 1024):
                hasher.update(block)
        digest = hasher.hexdigest()
        modified = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.UTC)
        return {
            "file_id": self._file_id(st) if self.stable_ids else None,
            "path": rel,
            "size": st.st_size,
            "modified": modified.isoformat().replace("+00:00", "Z"),
            "created": modified.isoformat().replace("+00:00", "Z"),
            "sha256": digest,
            "quick_xor_hash": None,
            "attributes": [],
            "_stamp": stamp,
            "_ino": st.st_ino,
        }

    def _file_id(self, st: os.stat_result) -> str:
        file_id = f"{st.st_dev:08x}:{st.st_ino:032x}"
        generation = self.generations.get(st.st_ino, 0)
        return f"{file_id}:{generation}" if generation else file_id

    def scan(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for native in sorted(self.root.rglob("*")):
            if native.name.startswith(TEMP_PREFIX) or native.is_symlink():
                continue
            if any(
                p.startswith(TRASH_PREFIX) for p in native.relative_to(self.root).parts
            ):
                continue
            item = self.item_for(native)
            if item is not None:
                found[item["path"]] = item
        return found

    def refresh(self) -> int:
        """Rescan and append changes to the journal; returns their number."""
        current = self.scan()
        before = self.index
        by_ino_before = (
            {i["_ino"]: i for i in before.values()} if self.stable_ids else {}
        )
        changes: list[dict[str, Any]] = []
        moved_from: set[str] = set()
        for path, item in current.items():
            old = before.get(path)
            if old is not None and (not self.stable_ids or old["_ino"] == item["_ino"]):
                if old["_stamp"] != item["_stamp"]:
                    changes.append({"kind": "modified", "item": item})
                continue
            origin = by_ino_before.get(item["_ino"])
            if origin is not None and origin["path"] not in current:
                moved_from.add(origin["path"])
                changes.append(
                    {"kind": "moved", "item": item, "old_path": origin["path"]},
                )
            else:
                changes.append({"kind": "created", "item": item})
        for path, item in before.items():
            if path not in current and path not in moved_from:
                if item["_ino"] not in self.kept:
                    self.generations[item["_ino"]] = (
                        self.generations.get(item["_ino"], 0) + 1
                    )
                changes.append(
                    {
                        "kind": "deleted",
                        "item": {"file_id": item["file_id"], "path": path},
                    },
                )
        for change in changes:
            self.seq += 1
            self.journal.append((self.seq, change))
        self.index = current
        return len(changes)

    def parse_cursor(self, cursor: Any) -> int | None:
        if not isinstance(cursor, str) or not cursor.startswith("j:"):
            return None
        epoch, _, seq = cursor[2:].partition(".")
        if epoch != self.epoch or not seq.isdigit():
            return None
        value = int(seq)
        if value < self.truncated_before or value > self.seq:
            return None
        return value


def public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _numbered(name: str, number: str) -> str:
    stem, dot, suffix = name.rpartition(".")
    if not dot or not stem:
        stem, suffix = name, ""
    return f"{stem} {number}.{suffix}" if suffix else f"{stem} {number}"


def _time(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value)


def _move_file(source: Path, destination: Path, *, copy: bool) -> None:
    """Fails instead of replacing a file. ``copy``: to another volume."""
    if copy:
        if destination.exists():
            raise FileExistsError(destination)
        shutil.copy2(source, destination)
    else:
        os.link(source, destination)
    source.unlink()


def _create_folder(folder: Path) -> list[Path]:
    """Create ``folder``; returns the created folders, innermost first."""
    created: list[Path] = []
    missing = folder
    while not missing.exists():
        created.append(missing)
        missing = missing.parent
    for path in reversed(created):
        path.mkdir()
    return created


def _remove_folders(created: list[Path]) -> None:
    for folder in created:
        with contextlib.suppress(OSError):
            folder.rmdir()


# --------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------


class SimAgent:
    """Agent side of one connection. Call :meth:`start`, then :meth:`stop`."""

    def __init__(
        self,
        transport: Transport,
        shares: list[SimShare],
        *,
        device_id: str = "d-sim",
        hostname: str = "SIM-PC",
        protocols: tuple[int, ...] = (1,),
        max_parallel_streams: int = 4,
        heartbeat_interval: float | None = None,
        rotate_ack: bool = True,
        trash_folder: Path | None = None,
        trash_volume: str = "D",
        can_delete: bool = True,
    ) -> None:
        self.transport = transport
        self.shares = {s.share_id: s for s in shares}
        self.device_id = device_id
        self.hostname = hostname
        self.protocols = protocols
        self.max_parallel_streams = max_parallel_streams
        self.heartbeat_interval = heartbeat_interval
        self.welcome: dict[str, Any] | None = None
        self.share_states: dict[str, str] = {}
        self.hints: dict[str, Any] = {}
        self.received: list[dict[str, Any]] = []
        self.tokens: list[str] = []
        self.revoked = False
        self.closed = asyncio.Event()
        self.welcomed = asyncio.Event()
        # fault injection
        self.busy_next = 0
        self.chunk_delay = 0.0
        self.chunk_size = protocol.MAX_CHUNK
        self.change_during_download = False
        self.drop_after_chunks: int | None = None
        self.paused = False
        self.heartbeats = True
        self.ignore: set[str] = set()
        #: Error code for the next ``move`` or ``delete``.
        self.fail_next_change: str | None = None
        self.rotate_ack = rotate_ack
        # native paths
        self.uploaded: set[Path] = set()
        self.recycled: list[Path] = []
        self.deleted: list[Path] = []
        #: False: an agent without the feature ``delete`` (before #194).
        self.can_delete = can_delete
        self.trash_folder = trash_folder
        self.trash_volume = trash_volume
        #: Files in the recycle bin: old path -> where it is now.
        self.recycle_bin: dict[Path, Path] = {}
        # streams
        self._credit: dict[str, int] = {}
        self._credit_event: dict[str, asyncio.Event] = {}
        self._cancelled: set[str] = set()
        self._uploads: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task] = set()
        self._runner: asyncio.Task | None = None
        self._hello_id = ""

    # -- lifecycle --

    async def start(self, *, wait: bool = True, timeout: float = 10) -> None:
        for share in self.shares.values():
            share.refresh()
        hello = protocol.envelope(
            protocol.HELLO,
            {
                "agent_version": "0.0.0-sim",
                "protocol": list(self.protocols),
                "device_id": self.device_id,
                "os": "Simulated Windows",
                "hostname": self.hostname,
                "shares": [s.describe() for s in self.shares.values()],
                "features": [
                    "range",
                    "upload",
                    *(["move"] if self.knows_modes else []),
                    *([protocol.FEATURE_DELETE] if self.deletes else []),
                ],
                **self._describe_trash(),
                "max_parallel_streams": self.max_parallel_streams,
            },
        )
        self._hello_id = hello["id"]
        await self.send(hello)
        self._runner = asyncio.ensure_future(self._run())
        if wait:
            await asyncio.wait(
                [
                    asyncio.ensure_future(self.welcomed.wait()),
                    asyncio.ensure_future(self.closed.wait()),
                ],
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not self.welcomed.is_set():
                msg = f"no welcome (close code {self.transport.close_code})"
                raise ConnectionError(msg)

    @property
    def knows_modes(self) -> bool:
        return any(s.mode is not None for s in self.shares.values())

    @property
    def deletes(self) -> bool:
        return self.knows_modes and self.can_delete

    def _describe_trash(self) -> dict[str, Any]:
        if not self.deletes:
            return {}
        return {"trash_folder": str(self.trash_folder) if self.trash_folder else None}

    async def stop(self, code: int = 1000) -> None:
        await self.transport.close(code)
        await self._shutdown()

    async def drop(self) -> None:
        """Simulate a lost connection (no close frame from the agent side)."""
        await self.transport.close(1006)
        await self._shutdown()

    async def _shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._runner is not None and self._runner is not asyncio.current_task():
            self._runner.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._runner
        self.closed.set()

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def send(self, message: dict[str, Any]) -> None:
        await self.transport.send_text(protocol.dumps(message))

    async def send_raw(self, data: str | bytes) -> None:
        if isinstance(data, bytes):
            await self.transport.send_bytes(data)
        else:
            await self.transport.send_text(data)

    async def reply(
        self,
        request: dict[str, Any],
        type_: str,
        body: dict[str, Any],
    ) -> None:
        await self.send(protocol.envelope(type_, body, reply_to=request["id"]))

    async def error(
        self,
        request: dict[str, Any],
        code: str,
        message: str = "",
        retry_after: int | None = None,
    ) -> None:
        await self.send(protocol.error(request["id"], code, message, retry_after))

    # -- notifications --

    async def changes_available(self, share_id: str) -> None:
        await self.send(
            protocol.envelope(protocol.CHANGES_AVAILABLE, {"share_id": share_id}),
        )

    async def shares_changed(self) -> None:
        await self.send(
            protocol.envelope(
                protocol.SHARES_CHANGED,
                {
                    "shares": [s.describe() for s in self.shares.values()],
                    **self._describe_trash(),
                },
            ),
        )

    async def heartbeat(self) -> None:
        await self.send(
            protocol.envelope(
                protocol.HEARTBEAT,
                {"queued_changes": 0, "hashing_pending": 0, "paused": self.paused},
            ),
        )

    async def settle(self, timeout: float = 10) -> None:
        """Wait until the server has finished handling everything sent so far.

        The consumer handles messages in order, so the answer to a heartbeat
        sent now arrives only after it has processed ``hello`` completely.
        """
        message = protocol.envelope(
            protocol.HEARTBEAT,
            {"queued_changes": 0, "hashing_pending": 0, "paused": self.paused},
        )
        await self.send(message)
        deadline = asyncio.get_running_loop().time() + timeout
        while not any(m.get("reply_to") == message["id"] for m in self.received):
            if self.closed.is_set() or asyncio.get_running_loop().time() > deadline:
                return
            await asyncio.sleep(0.01)

    def truncate_journal(self, share_id: str) -> None:
        share = self.shares[share_id]
        share.refresh()
        share.truncated_before = share.seq
        share.journal.clear()

    # -- main loop --

    async def _run(self) -> None:
        try:
            while True:
                frame = await self.transport.receive()
                if frame is None:
                    break
                if isinstance(frame, bytes):
                    await self._on_binary(frame)
                    continue
                message = json.loads(frame)
                self.received.append(message)
                await self._dispatch(message)
        finally:
            for task in list(self._tasks):
                task.cancel()
            self.closed.set()

    async def _heartbeat_loop(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            if self.heartbeats:
                await self.heartbeat()

    async def _dispatch(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        body = message.get("body") or {}
        if kind in self.ignore:
            return
        if kind in {protocol.WELCOME, protocol.SHARES_STATE}:
            self.welcome = body if kind == protocol.WELCOME else self.welcome
            self.share_states = {
                s["share_id"]: s["state"] for s in body.get("shares", [])
            }
            self.hints = body.get("hints") or {}
            if kind == protocol.WELCOME and not self.welcomed.is_set():
                self.welcomed.set()
                interval = (
                    self.heartbeat_interval or body.get("heartbeat_interval") or 30
                )
                self._spawn(self._heartbeat_loop(float(interval)))
            taken_over = [
                self.shares[s["share_id"]].take_over(s.get("mode"))
                for s in body.get("shares", [])
                if s["share_id"] in self.shares
            ]
            if any(taken_over):
                await self.shares_changed()
        elif kind == protocol.ROTATE_TOKEN:
            self.tokens.append(body.get("token"))
            if self.rotate_ack:
                await self.reply(message, protocol.ROTATE_ACK, {})
        elif kind == protocol.REVOKED:
            self.revoked = True
        elif kind == protocol.CONFIGURE:
            self.hints = body.get("hints") or self.hints
            await self.reply(message, protocol.CONFIGURE_ACK, {})
        elif kind == protocol.STREAM_CREDIT:
            stream_id = body.get("stream_id")
            if stream_id in self._credit:
                self._credit[stream_id] += int(body.get("bytes") or 0)
                self._credit_event[stream_id].set()
        elif kind == protocol.STREAM_CANCEL:
            stream_id = body.get("stream_id")
            self._cancelled.add(stream_id)
            if stream_id in self._credit_event:
                self._credit_event[stream_id].set()
            upload = self._uploads.pop(stream_id, None)
            if upload is not None:
                self._discard_upload(upload)
        elif kind == protocol.STREAM_END:
            await self._finish_upload(message)
        elif kind == protocol.LIST:
            await self._list(message)
        elif kind == protocol.CHANGES:
            await self._changes(message)
        elif kind == protocol.STAT:
            await self._stat(message)
        elif kind == protocol.LIST_FOLDER and self.knows_modes:
            await self._list_folder(message)
        elif (kind in {protocol.MOVE, protocol.DELETE} and self.knows_modes) or (
            kind in {protocol.FIND_DELETED, protocol.RESTORE, protocol.PURGE}
            and self.deletes
        ):
            await self._change(message)
        elif kind == protocol.DOWNLOAD:
            self._spawn(self._download(message))
        elif kind == protocol.UPLOAD:
            await self._upload(message)
        elif kind in {protocol.HEARTBEAT_ACK, protocol.ERROR}:
            pass
        elif message.get("reply_to") is None:
            await self.error(message, protocol.INVALID_REQUEST, f"unknown type {kind}")

    def _share(self, body: dict[str, Any]) -> SimShare | None:
        share = self.shares.get(body.get("share_id"))
        if share is None or self.share_states.get(share.share_id) != "enabled":
            return None
        return share

    # -- requests --

    async def _list(self, message: dict[str, Any]) -> None:
        body = message["body"]
        share = self._share(body)
        if share is None:
            await self.error(message, protocol.SHARE_UNKNOWN)
            return
        size = max(1, min(int(body.get("page_size") or 1000), 5000))
        token = body.get("page_token")
        if token is None:
            share.refresh()
            snapshot = sorted(share.index.values(), key=lambda i: i["path"])
            start, cursor = 0, share.cursor
            self._listing = {"items": snapshot, "cursor": cursor}
        else:
            listing = getattr(self, "_listing", None)
            start = int(token) if str(token).isdigit() else -1
            if listing is None or start < 0:
                await self.error(message, protocol.INVALID_REQUEST, "bad page token")
                return
            snapshot, cursor = listing["items"], listing["cursor"]
        page = snapshot[start : start + size]
        more = start + size < len(snapshot)
        await self.reply(
            message,
            protocol.LIST_RESULT,
            {
                "items": [public(i) for i in page],
                "page_token": str(start + size) if more else None,
                "cursor": None if more else cursor,
            },
        )

    async def _changes(self, message: dict[str, Any]) -> None:
        body = message["body"]
        share = self._share(body)
        if share is None:
            await self.error(message, protocol.SHARE_UNKNOWN)
            return
        share.refresh()
        position = share.parse_cursor(body.get("cursor"))
        if position is None:
            await self.reply(
                message,
                protocol.CHANGES_RESULT,
                {"changes": [], "cursor": None, "has_more": False, "reset": True},
            )
            return
        limit = max(1, min(int(body.get("limit") or 1000), 5000))
        pending = [(seq, c) for seq, c in share.journal if seq > position]
        page = pending[:limit]
        cursor = f"j:{share.epoch}.{page[-1][0]}" if page else share.cursor
        await self.reply(
            message,
            protocol.CHANGES_RESULT,
            {
                "changes": [
                    {**change, "item": public(change["item"])} for _, change in page
                ],
                "cursor": cursor,
                "has_more": len(pending) > limit,
                "reset": False,
            },
        )

    async def _stat(self, message: dict[str, Any]) -> None:
        body = message["body"]
        share = self._share(body)
        if share is None:
            await self.error(message, protocol.SHARE_UNKNOWN)
            return
        native = share.resolve(body.get("path"))
        if native is None:
            await self.error(message, protocol.OUTSIDE_SHARE)
            return
        item = share.item_for(native)
        if (
            item is not None
            and body.get("file_id")
            and item["file_id"]
            and item["file_id"] != body["file_id"]
        ):
            item = None
        await self.reply(
            message,
            protocol.STAT_RESULT,
            {"exists": item is not None, "item": public(item) if item else None},
        )

    async def _list_folder(self, message: dict[str, Any]) -> None:
        body = message["body"]
        share = self._share(body)
        if share is None:
            await self.error(message, protocol.SHARE_UNKNOWN)
            return
        folder = share.resolve(body.get("folder"))
        if folder is None:
            await self.error(message, protocol.OUTSIDE_SHARE)
            return
        files = sorted(folder.iterdir()) if folder.is_dir() else []
        items = [
            public(item)
            for path in files
            if not path.name.startswith(TEMP_PREFIX)
            and (item := share.item_for(path)) is not None
        ]
        size = max(1, min(int(body.get("page_size") or 1000), 1000))
        start = int(body.get("page_token") or 0)
        more = start + size < len(items)
        await self.reply(
            message,
            protocol.LIST_FOLDER_RESULT,
            {
                "items": items[start : start + size],
                "page_token": str(start + size) if more else None,
            },
        )

    # -- move, delete and restore --

    async def _change(self, message: dict[str, Any]) -> None:
        code, result = self._apply_change(message["type"], message["body"])
        if code is not None:
            await self.error(message, code)
        else:
            await self.reply(message, f"{message['type']}_result", result)

    def _apply_change(
        self,
        type_: str,
        body: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any]]:
        """``(error code, result)``. Everything is checked before the one step
        that changes something."""
        if self.fail_next_change is not None:
            code, self.fail_next_change = self.fail_next_change, None
            return code, {}
        share = self._share(body)
        target_id = body.get("target_share_id") or body.get("share_id")
        target = self._share({"share_id": target_id})
        if share is None or target is None:
            return protocol.SHARE_UNKNOWN, {}
        needed = self._needed_mode(type_, body.get("reason"))
        if needed is None or not share.allows(needed):
            return protocol.MODE_NOT_ALLOWED, {}
        if target is not share and not target.allows("upload_only"):
            return protocol.MODE_NOT_ALLOWED, {}
        if self.paused:
            return protocol.BUSY, {}
        if type_ == protocol.FIND_DELETED:
            return None, self._find_deleted(share, body)
        if type_ in {protocol.RESTORE, protocol.PURGE}:
            return self._change_deleted(type_, share, body)
        native = share.resolve(body.get("path"))
        if native is None:
            return protocol.OUTSIDE_SHARE, {}
        item = share.item_for(native)
        if item is None or item["file_id"] != body.get("file_id"):
            return protocol.NOT_FOUND, {}
        if item["size"] != body["size"] or _time(item["modified"]) != _time(
            body["modified"],
        ):
            return protocol.CHANGED, {}
        if type_ == protocol.DELETE:
            return self._remove(share, native, body["reason"])
        if target.volume != share.volume:
            return protocol.OTHER_VOLUME, {}
        return self._put(native, target, body)

    def _needed_mode(self, type_: str, reason: Any) -> str | None:
        if type_ == protocol.FIND_DELETED:
            return "read_only"
        if type_ != protocol.DELETE:
            return "move_rename"
        modes = {
            protocol.REASON_UNDO_UPLOAD: "upload_only",
            protocol.REASON_MOVED: "move_rename",
        }
        if self.deletes:
            modes[protocol.REASON_IDENTICAL] = "move_rename"
            modes[protocol.REASON_DOCUMENT] = "move_rename_delete"
        return modes.get(reason)

    @staticmethod
    def _put(
        native: Path,
        target: SimShare,
        body: dict[str, Any],
        *,
        copy: bool = False,
    ) -> tuple[str | None, dict[str, Any]]:
        """Move ``native`` to ``folder`` and ``name`` without replacing a file."""
        name = body.get("name") or ""
        folder = target.resolve(body.get("folder"))
        if folder is None or target.resolve(f"/{name}") is None or "/" in name:
            return protocol.REFUSED, {}
        created = _create_folder(folder)
        destination = folder / name
        try:
            _move_file(native, destination, copy=copy)
        except FileExistsError:
            _remove_folders(created)
            return protocol.NAME_TAKEN, {}
        moved = target.item_for(destination)
        return None, {"path": moved["path"], "item": public(moved)}

    def _remove(
        self,
        share: SimShare,
        native: Path,
        reason: str,
    ) -> tuple[str | None, dict[str, Any]]:
        undo = reason == protocol.REASON_UNDO_UPLOAD
        if undo and native not in self.uploaded:
            return protocol.REFUSED, {}
        if share.recycle_bin and not undo:
            place = share.root.parent / ".recycle-bin" / uuid.uuid4().hex
            place.parent.mkdir(exist_ok=True)
            share.kept.add(native.stat().st_ino)
            native.rename(place)
            self.recycle_bin[native] = place
            self.recycled.append(native)
            return None, {"location": protocol.RECYCLE_BIN, "trash_path": None}
        if self.trash_folder is not None and reason in {
            protocol.REASON_IDENTICAL,
            protocol.REASON_DOCUMENT,
        }:
            return None, self._trash(share, native)
        native.unlink()
        self.deleted.append(native)
        return None, {"location": protocol.DELETED, "trash_path": None}

    def _trash_root(self, share: SimShare) -> Path:
        return self.trash_folder / f"{TRASH_PREFIX} {share.name} ({share.share_id})"

    def _trash(self, share: SimShare, native: Path) -> dict[str, Any]:
        wanted = self._trash_root(share) / native.relative_to(share.root)
        _create_folder(wanted.parent)
        place, number = wanted, 0
        while place.exists():
            number += 1
            place = wanted.with_name(f"{wanted.stem} (PPL-{number}){wanted.suffix}")
        _move_file(native, place, copy=self.trash_volume != share.volume)
        share.kept.add(place.stat().st_ino)
        return self._in_trash(share, place)

    def _in_trash(self, share: SimShare, place: Path) -> dict[str, Any]:
        return {
            "location": protocol.TRASH_FOLDER,
            "trash_path": "/" + place.relative_to(self.trash_folder).as_posix(),
            **self._state(share, place),
        }

    @staticmethod
    def _state(share: SimShare, place: Path) -> dict[str, Any]:
        st = place.stat()
        modified = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.UTC)
        return {
            "file_id": share._file_id(st) if share.stable_ids else None,
            "size": st.st_size,
            "modified": modified.isoformat().replace("+00:00", "Z"),
        }

    def _is(self, share: SimShare, place: Path, body: dict[str, Any]) -> bool:
        state = self._state(share, place)
        return (state["file_id"], state["size"], _time(state["modified"])) == (
            body.get("file_id"),
            body.get("size"),
            _time(body["modified"]),
        )

    def _recycled(self, share: SimShare, body: dict[str, Any]) -> Path | None:
        """The old path of a file of ``share`` in the recycle bin."""
        return next(
            (
                native
                for native, place in self.recycle_bin.items()
                if native.is_relative_to(share.root) and self._is(share, place, body)
            ),
            None,
        )

    def _find_deleted(self, share: SimShare, body: dict[str, Any]) -> dict[str, Any]:
        if self._recycled(share, body) is not None:
            return {"location": protocol.RECYCLE_BIN, "trash_path": None}
        if self.trash_folder is not None:
            wanted = self._trash_root(share) / body["path"].lstrip("/")
            # after a copy the file has another ID
            expected = (body["size"], _time(body["modified"]))
            for place in sorted(wanted.parent.glob("*")):
                state = self._state(share, place)
                if (state["size"], _time(state["modified"])) == expected:
                    return self._in_trash(share, place)
        return {"location": None, "trash_path": None}

    def _change_deleted(
        self,
        type_: str,
        share: SimShare,
        body: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any]]:
        native = None
        if body.get("trash_path") is None:
            native = self._recycled(share, body)
            place = self.recycle_bin.get(native)
        else:
            root = self.trash_folder and self._trash_root(share)
            place = root and self.trash_folder / body["trash_path"].lstrip("/")
            if place and not place.resolve().is_relative_to(root.resolve()):
                return protocol.REFUSED, {}
        if place is None or not place.is_file():
            return protocol.NOT_FOUND, {}
        if not self._is(share, place, body):
            return protocol.CHANGED, {}
        inode = place.stat().st_ino
        if type_ == protocol.PURGE:
            place.unlink()
            code, result = None, {}
        else:
            other_volume = native is None and self.trash_volume != share.volume
            code, result = self._put(place, share, body, copy=other_volume)
        if code is None:
            self.recycle_bin.pop(native, None)
            share.kept.discard(inode)
        return code, result

    async def _take_credit(self, stream_id: str, want: int) -> int:
        while self._credit[stream_id] <= 0:
            if stream_id in self._cancelled:
                raise asyncio.CancelledError
            self._credit_event[stream_id].clear()
            await self._credit_event[stream_id].wait()
        if stream_id in self._cancelled:
            raise asyncio.CancelledError
        allowed = min(want, self._credit[stream_id])
        self._credit[stream_id] -= allowed
        return allowed

    async def _download(self, message: dict[str, Any]) -> None:
        body = message["body"]
        stream_id = message["id"]
        if self.busy_next > 0:
            self.busy_next -= 1
            await self.error(message, protocol.BUSY, "busy (injected)", 1)
            return
        share = self._share(body)
        if share is None:
            await self.error(message, protocol.SHARE_UNKNOWN)
            return
        native = share.resolve(body.get("path"))
        if native is None:
            await self.error(message, protocol.OUTSIDE_SHARE)
            return
        item = share.item_for(native)
        if item is None or (
            body.get("file_id")
            and item["file_id"]
            and item["file_id"] != body["file_id"]
        ):
            await self.error(message, protocol.NOT_FOUND)
            return
        size = item["size"]
        requested = body.get("range") or {}
        start = int(requested.get("start") or 0)
        end = requested.get("end")
        end = size - 1 if end is None else min(int(end), size - 1)
        self._credit[stream_id] = protocol.INITIAL_CREDIT
        self._credit_event[stream_id] = asyncio.Event()
        digest = hashlib.sha256()
        sent = 0
        seq = 0
        try:
            await self.reply(
                message,
                protocol.STREAM_START,
                {
                    "size": size,
                    "sha256": item["sha256"] if not requested else None,
                    "modified": item["modified"],
                },
            )
            # read-only, never blocks other programs (no locks on POSIX)
            with native.open("rb") as handle:
                handle.seek(start)
                remaining = max(0, end - start + 1)
                while remaining > 0:
                    allowed = await self._take_credit(
                        stream_id,
                        min(self.chunk_size, remaining),
                    )
                    data = handle.read(allowed)
                    if not data:
                        break
                    digest.update(data)
                    await self.transport.send_bytes(
                        protocol.encode_chunk(stream_id, seq, data),
                    )
                    seq += 1
                    sent += len(data)
                    remaining -= len(data)
                    if (
                        self.drop_after_chunks is not None
                        and seq >= self.drop_after_chunks
                    ):
                        await self.drop()
                        return
                    if self.change_during_download and seq == 1:
                        self.change_during_download = False
                        await self.error(
                            message,
                            protocol.CHANGED,
                            "file changed (injected)",
                        )
                        return
                    if self.chunk_delay:
                        await asyncio.sleep(self.chunk_delay)
            await self.reply(
                message,
                protocol.STREAM_END,
                {"bytes": sent, "sha256": digest.hexdigest()},
            )
        except asyncio.CancelledError:
            return
        finally:
            self._credit.pop(stream_id, None)
            self._credit_event.pop(stream_id, None)

    # -- upload --

    async def _upload(self, message: dict[str, Any]) -> None:
        body = message["body"]
        share = self._share(body)
        if share is None:
            await self.error(message, protocol.SHARE_UNKNOWN)
            return
        if not share.allows("upload_only"):
            await self.error(message, protocol.UPLOAD_NOT_ALLOWED)
            return
        name = body.get("name")
        folder = share.resolve(body.get("folder") or "/")
        if (
            folder is None
            or not isinstance(name, str)
            or not name
            or "/" in name
            or "\\" in name
            or name in {".", ".."}
        ):
            await self.error(message, protocol.OUTSIDE_SHARE)
            return
        fail = body.get("conflict") == "fail" and self.knows_modes
        if fail and (folder / name).exists():
            await self.error(message, protocol.NAME_TAKEN)
            return
        created = _create_folder(folder)
        stream_id = protocol.new_id()
        temp = folder / f"{TEMP_PREFIX}{stream_id}.tmp"
        handle = temp.open("xb")  # CreateNew: never an existing file
        self._uploads[stream_id] = {
            "request": message,
            "share": share,
            "folder": folder,
            "name": name,
            "fail": fail,
            "temp": temp,
            "handle": handle,
            "created": created,
            "size": int(body.get("size") or 0),
            "sha256": body.get("sha256"),
            "received": 0,
            "seq": 0,
            "hash": hashlib.sha256(),
            "credit": protocol.INITIAL_CREDIT,
        }
        await self.reply(message, protocol.UPLOAD_READY, {"stream_id": stream_id})

    async def _on_binary(self, frame: bytes) -> None:
        stream_id, seq, payload = protocol.decode_chunk(frame)
        upload = self._uploads.get(stream_id)
        if upload is None:
            return
        if (
            seq != upload["seq"]
            or len(payload) > upload["credit"]
            or upload["received"] + len(payload) > upload["size"]
        ):
            self._uploads.pop(stream_id, None)
            self._discard_upload(upload)
            await self.error(
                upload["request"],
                protocol.INVALID_REQUEST,
                "bad upload chunk",
            )
            return
        upload["seq"] += 1
        upload["credit"] -= len(payload)
        upload["received"] += len(payload)
        upload["hash"].update(payload)
        upload["handle"].write(payload)
        upload["credit"] += len(payload)
        await self.send(
            protocol.envelope(
                protocol.STREAM_CREDIT,
                {"stream_id": stream_id, "bytes": len(payload)},
            ),
        )

    async def _finish_upload(self, message: dict[str, Any]) -> None:
        stream_id = protocol.stream_id_of(message)
        upload = self._uploads.pop(stream_id or "", None)
        if upload is None:
            for key, candidate in list(self._uploads.items()):
                if candidate["request"]["id"] == message.get("reply_to"):
                    upload = self._uploads.pop(key)
                    break
        if upload is None:
            return
        upload["handle"].close()
        digest = upload["hash"].hexdigest()
        if upload["received"] != upload["size"] or (
            upload["sha256"] and str(upload["sha256"]).lower() != digest
        ):
            self._discard_upload(upload)
            await self.error(upload["request"], protocol.HASH_MISMATCH)
            return
        target = upload["folder"] / upload["name"]
        n = 0
        while True:
            try:
                # link + unlink of the temp file: fails instead of replacing
                os.link(upload["temp"], target)
                break
            except FileExistsError:
                if upload["fail"]:
                    self._discard_upload(upload)
                    await self.error(upload["request"], protocol.NAME_TAKEN)
                    return
                n += 1
                number = f"(PPL-{n})" if self.knows_modes else f"({n})"
                target = upload["folder"] / _numbered(upload["name"], number)
        upload["temp"].unlink()
        self.uploaded.add(target)
        share: SimShare = upload["share"]
        share.refresh()
        item = share.item_for(target)
        await self.reply(
            upload["request"],
            protocol.UPLOAD_RESULT,
            {"path": item["path"], "item": public(item)},
        )

    @staticmethod
    def _discard_upload(upload: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            upload["handle"].close()
        with contextlib.suppress(FileNotFoundError):
            upload["temp"].unlink()
        _remove_folders(upload["created"])


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _parse_args(argv: list[str]) -> argparse.Namespace:  # pragma: no cover
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", help="wss://<paperless>/ws/sources/agent/")
    parser.add_argument("--token", help="device token")
    parser.add_argument(
        "--pair",
        metavar="BASE_URL",
        help="pair first with this paperless URL",
    )
    parser.add_argument("--code", help="pairing code for --pair")
    parser.add_argument("--share", action="append", default=[], metavar="NAME=FOLDER")
    parser.add_argument("--mode", action="append", default=[], metavar="NAME=MODE")
    parser.add_argument("--device-id", default="d-sim-cli")
    parser.add_argument("--hostname", default="SIM-PC")
    return parser.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:  # pragma: no cover
    try:
        import websockets
    except ImportError:
        print("The command line mode needs the 'websockets' package.", file=sys.stderr)  # noqa: T201
        return 2
    token, url = args.token, args.url
    if args.pair:
        import httpx

        response = httpx.post(
            args.pair.rstrip("/") + "/api/sources/agent/pair/",
            json={
                "code": args.code,
                "device_id": args.device_id,
                "device_name": args.hostname,
                "agent_version": "0.0.0-sim",
            },
        )
        response.raise_for_status()
        data = response.json()
        token, url = data["device_token"], url or data["ws_url"]
        print(f"Paired as device {data['device']}; token: {token}")  # noqa: T201
    shares = []
    modes = dict(spec.split("=", 1) for spec in args.mode)
    for spec in args.share:
        name, _, folder = spec.partition("=")
        shares.append(
            SimShare(
                share_id=f"s-{hashlib.sha256(name.encode()).hexdigest()[:8]}",
                root=Path(folder),
                name=name,
                mode=modes.get(name, MODES[0]),
            ),
        )
    async with websockets.connect(
        url,
        subprotocols=[protocol_subprotocol()],
        additional_headers={"Authorization": f"Bearer {token}"},
    ) as connection:
        agent = SimAgent(
            WebsocketsTransport(connection),
            shares,
            device_id=args.device_id,
            hostname=args.hostname,
        )
        await agent.start()
        print("Connected; share states:", agent.share_states)  # noqa: T201
        await agent.closed.wait()
        print("Closed with", agent.transport.close_code)  # noqa: T201
    return 0


def protocol_subprotocol() -> str:
    from sources_windows_agent.conf import SUBPROTOCOL

    return SUBPROTOCOL


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_main(_parse_args(sys.argv[1:]))))
