"""Requests and streams from any process to a connected agent (#85).

The agent's WebSocket is held by an :class:`~sources_windows_agent.consumer.AgentConsumer`
in one web process. Adapters run elsewhere: in Celery workers (sync, OCR) or
in other web processes (download proxy). They reach the agent through the
channel layer:

1. Look up the consumer's channel in the presence registry; no entry means
   the device is offline → :class:`~sources.exceptions.SourceUnavailable`
   at once.
2. Create a reply channel (``channel_layer.new_channel()``) and send
   ``agent.request`` with the protocol envelope to the consumer.
3. The consumer forwards answers (``agent.reply``) and stream chunks
   (``agent.chunk``) for that request id to the reply channel, and
   ``agent.gone`` if the connection drops.

Downloads use credit-based flow control end to end: the agent may send 1 MiB
ahead; :class:`AgentDownload` grants more only as the caller reads. Memory
per stream therefore stays bounded (about 1 MiB plus one chunk), also for
files of many GB, and the channel layer never holds more than a few chunks
per stream. Uploads do the same in the other direction with the credit the
agent grants.

The bridge is synchronous for its callers. All channel layer traffic runs on
one background event loop per process, because channel layers bind their
connections and subscriptions to the loop that created them.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import logging
import os
import threading
import time
from typing import TYPE_CHECKING
from typing import Any

from channels.layers import get_channel_layer

from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.exceptions import SourceError
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UploadNotSupported
from sources_windows_agent import conf
from sources_windows_agent import presence
from sources_windows_agent import protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Coroutine
    from typing import BinaryIO

logger = logging.getLogger("paperless.sources.windows_agent")

#: Grant more download credit once this many bytes were consumed.
CREDIT_STEP = 256 * 1024


class AgentError(SourceError):
    """The agent answered a request with ``error``."""

    def __init__(
        self,
        code: str,
        message: str = "",
        retry_after: float | None = None,
    ) -> None:
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"{code}: {message}" if message else code)


class StreamChanged(SourceUnavailable):
    """The file changed while it was read (``changed``); retry once."""


def map_error(
    code: str,
    message: str = "",
    retry_after: float | None = None,
) -> SourceError:
    """Protocol error code → exception of ``sources.exceptions``."""
    if code == protocol.NOT_FOUND:
        return ItemNotFound(message or code)
    if code == protocol.BUSY:
        return Throttled(retry_after or 5.0, message or "The agent is busy")
    if code == protocol.CHANGED:
        return StreamChanged(message or "The file changed while it was read")
    if code == protocol.UPLOAD_NOT_ALLOWED:
        return UploadNotSupported(message or "Uploads are not allowed for this folder")
    if code == protocol.NAME_TAKEN:
        return NameTaken(message or code)
    if code == protocol.LOCKED:
        return FileLocked(message or "The file is open in another program.")
    if code == protocol.OTHER_VOLUME:
        return NotAtomic(message or code)
    if code in {protocol.MODE_NOT_ALLOWED, protocol.REFUSED}:
        return OperationRefused(message or code)
    if code in {protocol.ACCESS_DENIED, protocol.SHARE_UNKNOWN, protocol.NO_SPACE}:
        return SourceUnavailable(f"{code}: {message}" if message else code)
    return AgentError(code, message, retry_after)


def map_move_error(
    code: str,
    message: str = "",
    retry_after: float | None = None,
) -> SourceError:
    """:func:`map_error` for requests that change an existing file."""
    if code == protocol.CHANGED:
        return FileChanged(message or code)
    if code in {protocol.ACCESS_DENIED, protocol.OUTSIDE_SHARE}:
        return OperationRefused(message or code)
    return map_error(code, message, retry_after)


# --------------------------------------------------------------------------
# Background event loop
# --------------------------------------------------------------------------


class _LoopThread:
    """One event loop per process, started on first use (also after fork)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._pid: int | None = None

    def loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if (
                self._loop is None
                or self._pid != os.getpid()
                or self._thread is None
                or not self._thread.is_alive()
            ):
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=loop.run_forever,
                    name="sources-agent-bridge",
                    daemon=True,
                )
                thread.start()
                self._loop, self._thread, self._pid = loop, thread, os.getpid()
            return self._loop

    def run(self, coro: Coroutine[Any, Any, Any], timeout: float | None = None) -> Any:
        loop = self.loop()
        if self._thread is threading.current_thread():  # pragma: no cover - misuse
            coro.close()
            msg = "The agent bridge must not be called from its own event loop"
            raise RuntimeError(msg)
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout)
        except BaseException:
            future.cancel()
            raise


LOOP = _LoopThread()


# --------------------------------------------------------------------------
# Reply channel
# --------------------------------------------------------------------------


class _Reply:
    """A reply channel with one reader task.

    Waiting on a local queue instead of ``layer.receive`` with a timeout:
    cancelling ``receive`` unsubscribes the channel on some layers (Redis
    pub/sub), and messages sent in the meantime would be lost.
    """

    def __init__(self, layer: Any) -> None:
        self.layer = layer
        self.channel = ""
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._reader: asyncio.Task | None = None

    async def open(self) -> _Reply:
        self.channel = await self.layer.new_channel(prefix="sources-agent-reply.")
        self._reader = asyncio.ensure_future(self._read())
        return self

    async def _read(self) -> None:
        while True:
            message = await self.layer.receive(self.channel)
            await self.queue.put(message)

    async def get(self, timeout: float) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except TimeoutError:
            raise SourceUnavailable(
                "The Windows agent did not answer in time",
            ) from None

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None


def _device_channel(device_pk: int) -> str:
    channel = presence.channel_for(device_pk)
    if channel is None:
        raise SourceUnavailable("The Windows agent is offline")
    return channel


def _layer() -> Any:
    layer = get_channel_layer()
    if layer is None:  # pragma: no cover - channels always configured
        raise SourceUnavailable("No channel layer configured")
    return layer


async def _open_request(
    layer: Any,
    channel: str,
    message: dict[str, Any],
) -> _Reply:
    reply = await _Reply(layer).open()
    await layer.send(
        channel,
        {"type": "agent.request", "message": message, "reply": reply.channel},
    )
    return reply


async def _release(layer: Any, channel: str, request_id: str) -> None:
    with contextlib.suppress(Exception):
        await layer.send(channel, {"type": "agent.release", "request_id": request_id})


def _final(
    event: dict[str, Any],
    error: Callable[..., SourceError] = map_error,
) -> dict[str, Any]:
    """The protocol message of an ``agent.reply`` event; raises on errors."""
    kind = event.get("type")
    if kind == "agent.gone":
        raise SourceUnavailable("The connection to the Windows agent was lost")
    if kind != "agent.reply":
        msg = f"Unexpected bridge event {kind!r}"
        raise SourceUnavailable(msg)
    message = event["message"]
    if message.get("type") == protocol.ERROR:
        body = message.get("body") or {}
        raise error(
            str(body.get("code") or protocol.INVALID_REQUEST),
            str(body.get("message") or ""),
            body.get("retry_after"),
        )
    return message


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def request(
    device_pk: int,
    type_: str,
    body: dict[str, Any],
    *,
    timeout: float | None = None,
    error: Callable[..., SourceError] = map_error,
) -> dict[str, Any]:
    """Send ``type_`` to the agent and return the body of its answer.

    Raises ``SourceUnavailable`` (offline, timeout, connection lost),
    or what ``error`` makes of the agent's error code.
    """
    if type_ not in protocol.SERVER_REQUESTS or type_ in {
        protocol.DOWNLOAD,
        protocol.UPLOAD,
    }:
        msg = f"{type_!r} is not a plain request"
        raise ValueError(msg)
    channel = _device_channel(device_pk)
    wait = timeout or conf.request_timeout()

    async def run() -> dict[str, Any]:
        layer = _layer()
        message = protocol.envelope(type_, body)
        reply = await _open_request(layer, channel, message)
        try:
            answer = _final(await reply.get(wait), error)
        except SourceUnavailable:
            await _release(layer, channel, message["id"])
            raise
        finally:
            await reply.close()
        return answer.get("body") or {}

    return LOOP.run(run())


class AgentDownload(io.RawIOBase):
    """A ``download`` as a readable binary stream with bounded memory.

    ``size``/``sha256``/``modified`` come from ``stream_start``. The SHA-256 of
    the received bytes is compared with ``stream_end``; a mismatch, a gap in
    ``seq``, ``changed`` or a lost connection raise ``SourceUnavailable``
    from :meth:`read`. Closing early sends ``stream_cancel``.
    """

    def __init__(self, device_pk: int, body: dict[str, Any]) -> None:
        super().__init__()
        # set before anything that can raise: IOBase.__del__ calls close()
        self._buffer = bytearray()
        self._done = False
        self._device_pk = device_pk
        self._channel = _device_channel(device_pk)
        self._body = body
        self._message = protocol.envelope(protocol.DOWNLOAD, body)
        self.request_id: str = self._message["id"]
        self._reply: _Reply | None = None
        self._failed: SourceError | None = None
        self._next_seq = 0
        self._received = 0
        self._consumed_since_grant = 0
        self._hash = hashlib.sha256()
        self.size: int | None = None
        self.sha256: str | None = None
        self.modified: str | None = None
        self.start: dict[str, Any] = {}
        LOOP.run(self._open())

    # -- async parts (bridge loop) --

    async def _open(self) -> None:
        layer = _layer()
        self._reply = await _open_request(layer, self._channel, self._message)
        try:
            event = await self._reply.get(conf.request_timeout())
            if event.get("type") == "agent.chunk":
                # chunk before stream_start: keep it
                self._on_chunk(event)
                event = await self._reply.get(conf.request_timeout())
            message = _final(event)
            if message.get("type") != protocol.STREAM_START:
                msg = f"Expected stream_start, got {message.get('type')!r}"
                raise AgentError(protocol.INVALID_REQUEST, msg)
        except BaseException:
            await _release(layer, self._channel, self.request_id)
            await self._reply.close()
            raise
        self.start = message.get("body") or {}
        self.size = self.start.get("size")
        self.sha256 = self.start.get("sha256")
        self.modified = self.start.get("modified")

    def _on_chunk(self, event: dict[str, Any]) -> None:
        seq = event.get("seq")
        if seq != self._next_seq:
            msg = f"Chunk {seq} out of order, expected {self._next_seq}"
            raise SourceUnavailable(msg)
        self._next_seq += 1
        data = event.get("data") or b""
        self._received += len(data)
        self._hash.update(data)
        self._buffer.extend(data)

    async def _pull(self) -> None:
        """Wait for the next chunk or the end of the stream."""
        assert self._reply is not None
        event = await self._reply.get(conf.stream_timeout())
        if event.get("type") == "agent.chunk":
            self._on_chunk(event)
            return
        message = _final(event)
        if message.get("type") != protocol.STREAM_END:
            msg = f"Unexpected {message.get('type')!r} in a download"
            raise AgentError(protocol.INVALID_REQUEST, msg)
        body = message.get("body") or {}
        if body.get("bytes") is not None and body["bytes"] != self._received:
            msg = f"Download incomplete: {self._received} of {body['bytes']} bytes"
            raise SourceUnavailable(msg)
        digest = self._hash.hexdigest()
        if body.get("sha256") and str(body["sha256"]).lower() != digest:
            msg = "Download checksum mismatch"
            raise SourceUnavailable(msg)
        self._done = True
        await self._reply.close()

    async def _grant(self, amount: int) -> None:
        await _layer().send(
            self._channel,
            {
                "type": "agent.send",
                "request_id": self.request_id,
                "message": protocol.envelope(
                    protocol.STREAM_CREDIT,
                    {"stream_id": self.request_id, "bytes": amount},
                ),
            },
        )

    async def _cancel(self) -> None:
        layer = _layer()
        with contextlib.suppress(Exception):
            await layer.send(
                self._channel,
                {
                    "type": "agent.send",
                    "request_id": self.request_id,
                    "message": protocol.envelope(
                        protocol.STREAM_CANCEL,
                        {"stream_id": self.request_id},
                    ),
                },
            )
        await _release(layer, self._channel, self.request_id)
        if self._reply is not None:
            await self._reply.close()

    # -- RawIOBase --

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self.closed:
            msg = "I/O operation on closed download"
            raise ValueError(msg)
        if self._failed is not None:
            raise self._failed
        try:
            while not self._buffer and not self._done:
                LOOP.run(self._pull())
        except SourceError as exc:
            self._failed = exc
            self._abort()
            raise
        n = min(len(buffer), len(self._buffer))
        buffer[:n] = self._buffer[:n]
        del self._buffer[:n]
        self._consumed_since_grant += n
        if not self._done and self._consumed_since_grant >= CREDIT_STEP:
            amount, self._consumed_since_grant = self._consumed_since_grant, 0
            LOOP.run(self._grant(amount))
        return n

    def _abort(self) -> None:
        if not self._done:
            self._done = True
            with contextlib.suppress(Exception):
                LOOP.run(self._cancel(), timeout=10)

    def close(self) -> None:
        if not self.closed:
            if not self._done:
                self._abort()
            self._buffer.clear()
        super().close()


def download(device_pk: int, body: dict[str, Any]) -> BinaryIO:
    """Open a ``download`` as a buffered binary stream (see :class:`AgentDownload`)."""
    raw = AgentDownload(device_pk, body)
    stream = io.BufferedReader(raw, buffer_size=protocol.MAX_CHUNK)
    stream.raw_download = raw  # type: ignore[attr-defined]
    return stream  # type: ignore[return-value]


def upload(
    device_pk: int,
    body: dict[str, Any],
    file: BinaryIO,
) -> dict[str, Any]:
    """Run the ``upload`` flow with the content of ``file``; returns the
    body of ``upload_result``. ``body`` needs ``size`` and ``sha256``."""
    channel = _device_channel(device_pk)
    size = int(body["size"])

    async def run() -> dict[str, Any]:
        layer = _layer()
        message = protocol.envelope(protocol.UPLOAD, body)
        request_id = message["id"]
        reply = await _open_request(layer, channel, message)
        # True once the agent ended the request itself (result or error)
        agent_done = False
        stream_id = ""

        def answer_of(event: dict[str, Any]) -> dict[str, Any]:
            nonlocal agent_done
            if (
                event.get("type") == "agent.gone"
                or (event.get("message") or {}).get("type") == protocol.ERROR
            ):
                agent_done = True
            return _final(event)

        def credit_of(answer: dict[str, Any]) -> int:
            if answer.get("type") != protocol.STREAM_CREDIT:
                msg = f"Unexpected {answer.get('type')!r} during upload"
                raise AgentError(protocol.INVALID_REQUEST, msg)
            return int((answer.get("body") or {}).get("bytes") or 0)

        try:
            ready = answer_of(await reply.get(conf.request_timeout()))
            if ready.get("type") != protocol.UPLOAD_READY:
                msg = f"Expected upload_ready, got {ready.get('type')!r}"
                raise AgentError(protocol.INVALID_REQUEST, msg)
            stream_id = str((ready.get("body") or {}).get("stream_id") or "")
            if not stream_id:
                raise AgentError(
                    protocol.INVALID_REQUEST,
                    "upload_ready without stream_id",
                )
            credit = protocol.INITIAL_CREDIT
            sent = 0
            seq = 0
            while sent < size:
                while credit <= 0:
                    credit += credit_of(
                        answer_of(await reply.get(conf.stream_timeout())),
                    )
                while not reply.queue.empty():  # grants that arrived meanwhile
                    credit += credit_of(answer_of(reply.queue.get_nowait()))
                chunk = await asyncio.to_thread(
                    file.read,
                    min(protocol.MAX_CHUNK, credit, size - sent),
                )
                if not chunk:
                    msg = "Upload file is shorter than announced"
                    raise SourceUnavailable(msg)
                await layer.send(
                    channel,
                    {
                        "type": "agent.binary",
                        "request_id": request_id,
                        "data": protocol.encode_chunk(stream_id, seq, chunk),
                    },
                )
                seq += 1
                sent += len(chunk)
                credit -= len(chunk)
            await layer.send(
                channel,
                {
                    "type": "agent.send",
                    "request_id": request_id,
                    "message": protocol.envelope(
                        protocol.STREAM_END,
                        {
                            "stream_id": stream_id,
                            "bytes": sent,
                            "sha256": body.get("sha256"),
                        },
                        reply_to=request_id,
                    ),
                },
            )
            while True:
                answer = answer_of(await reply.get(conf.request_timeout()))
                if answer.get("type") == protocol.STREAM_CREDIT:
                    continue
                agent_done = True
                if answer.get("type") != protocol.UPLOAD_RESULT:
                    msg = f"Expected upload_result, got {answer.get('type')!r}"
                    raise AgentError(protocol.INVALID_REQUEST, msg)
                return answer.get("body") or {}
        finally:
            if not agent_done:
                # aborted on our side: the agent removes its temp file
                with contextlib.suppress(Exception):
                    await layer.send(
                        channel,
                        {
                            "type": "agent.send",
                            "request_id": request_id,
                            "message": protocol.envelope(
                                protocol.STREAM_CANCEL,
                                {"stream_id": stream_id or request_id},
                            ),
                        },
                    )
            await _release(layer, channel, request_id)
            await reply.close()

    started = time.monotonic()
    try:
        return LOOP.run(run())
    finally:
        logger.debug(
            "Upload to agent %s took %.1fs",
            device_pk,
            time.monotonic() - started,
        )
