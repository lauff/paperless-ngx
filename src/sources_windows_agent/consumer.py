"""WebSocket endpoint ``/ws/sources/agent/`` (#83, #91).

One :class:`AgentConsumer` per connected agent. It

* authenticates the device token from the ``Authorization`` header (never
  cookies, never the URL), insists on the subprotocol ``paperless-agent.v1``
  and TLS, and refuses browsers (``Origin`` header);
* runs the handshake (``hello`` → ``welcome``), heartbeats, share updates
  and token rotation;
* registers the connection in :mod:`~sources_windows_agent.presence`, so
  the bridge in any process can reach it, and closes an older connection of
  the same device with ``4409``;
* forwards requests from the bridge to the agent and the agent's answers and
  stream chunks back to the requester's reply channel.

Server-side checks do not rely on the agent: only requests for shares that
are enabled (and, for uploads, allow uploads) are forwarded, and there is no
message type that could change an existing file.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import ipaddress
import logging
import time
from typing import Any

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.core.cache import cache

from sources_windows_agent import conf
from sources_windows_agent import notifications
from sources_windows_agent import presence
from sources_windows_agent import protocol
from sources_windows_agent import services

logger = logging.getLogger("paperless.sources.windows_agent")

#: Seconds an agent has to send ``hello`` after connecting.
HELLO_TIMEOUT = 30
#: Grace period of the old token during a rotation.
ROTATION_GRACE = datetime.timedelta(minutes=10)
#: Default for ``max_parallel_streams`` if ``hello`` does not say.
DEFAULT_PARALLEL_STREAMS = 4


def _header(scope: dict[str, Any], name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _client_ip(scope: dict[str, Any]) -> str:
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


def _is_trusted_proxy(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in getattr(settings, "TRUSTED_PROXIES", None) or []:
        try:
            if address in ipaddress.ip_network(str(entry).strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def is_secure(scope: dict[str, Any]) -> bool:
    """TLS, directly or terminated by a trusted reverse proxy."""
    if scope.get("scheme") in {"wss", "https"}:
        return True
    forwarded = (_header(scope, b"x-forwarded-proto") or "").split(",")[0].strip()
    return forwarded.lower() in {"https", "wss"} and _is_trusted_proxy(
        _client_ip(scope),
    )


def connect_allowed(ip: str) -> bool:
    """Count a connection attempt; ``False`` beyond the per-minute limit."""
    key = f"sources_agent:connects:{ip}:{int(time.time()) // 60}"
    if cache.add(key, 1, timeout=70):
        return True
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=70)
        return True
    return count <= conf.max_connects_per_minute()


class AgentConsumer(AsyncWebsocketConsumer):
    """Server end of one agent connection."""

    device: Any = None
    used_previous_token = False
    ready = False

    # ------------------------------------------------------------------
    # connection lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        self.pending: dict[str, dict[str, Any]] = {}
        self.stream_routes: dict[str, str] = {}
        self.max_streams = DEFAULT_PARALLEL_STREAMS
        self.paused = False
        self.last_heartbeat = time.monotonic()
        self.tasks: list[asyncio.Task] = []
        self.rotation_id: str | None = None

        scope = self.scope
        ip = _client_ip(scope)
        if _header(scope, b"origin") is not None:
            logger.warning("Refused agent connection with Origin header from %s", ip)
            await self.close()
            return
        if protocol_subprotocol() not in (scope.get("subprotocols") or []):
            logger.warning("Refused agent connection without subprotocol from %s", ip)
            await self.close()
            return
        await self.accept(subprotocol=protocol_subprotocol())
        if not await database_sync_to_async(connect_allowed)(ip):
            logger.warning("Too many agent connection attempts from %s", ip)
            await self.close(code=protocol.CLOSE_TOO_MANY_CONNECTS)
            return
        if not conf.allow_insecure() and not is_secure(scope):
            logger.warning("Refused unencrypted agent connection from %s", ip)
            await self.close(code=protocol.CLOSE_PROTOCOL_ERROR, reason="TLS required")
            return
        auth = _header(scope, b"authorization") or ""
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        device, previous = await database_sync_to_async(services.authenticate)(token)
        if device is None:
            logger.warning("Refused unauthenticated agent connection from %s", ip)
            await self.close(code=protocol.CLOSE_UNAUTHORIZED)
            return
        self.device = device
        self.used_previous_token = previous
        self.tasks.append(asyncio.ensure_future(self._hello_watchdog()))

    async def disconnect(self, code: int) -> None:
        await self._cleanup()
        if self.device is not None:
            logger.info("Windows agent %s disconnected (%s)", self.device.pk, code)

    async def _cleanup(self) -> None:
        """Release everything of this connection (idempotent)."""
        for task in getattr(self, "tasks", []):
            if task is not asyncio.current_task():
                task.cancel()
        self.tasks = []
        if self.device is None:
            return
        for request_id, entry in list(getattr(self, "pending", {}).items()):
            await self._notify(
                entry["reply"],
                {"type": "agent.gone", "request_id": request_id},
            )
        self.pending = {}
        self.stream_routes = {}
        if self.ready:
            device_pk = self.device.pk
            channel = self.channel_name

            def unregister() -> None:
                removed = presence.unregister(device_pk, channel)
                # expired entries count as ours; a newer connection does not
                if removed or presence.channel_for(device_pk) is None:
                    services.mark_disconnected(device_pk)

            await database_sync_to_async(unregister)()
            self.ready = False

    async def _close(self, code: int, reason: str = "") -> None:
        with contextlib.suppress(Exception):
            await self.close(code=code, reason=reason or None)
        await self._cleanup()

    async def _hello_watchdog(self) -> None:
        await asyncio.sleep(HELLO_TIMEOUT)
        if not self.ready:
            await self._close(protocol.CLOSE_PROTOCOL_ERROR, "hello expected")

    async def _heartbeat_watchdog(self) -> None:
        interval = conf.heartbeat_interval()
        while True:
            await asyncio.sleep(interval)
            if time.monotonic() - self.last_heartbeat > 3 * interval:
                logger.info("Windows agent %s missed 3 heartbeats", self.device.pk)
                await self._close(1000, "heartbeat timeout")
                return

    # ------------------------------------------------------------------
    # frames from the agent
    # ------------------------------------------------------------------

    async def receive(
        self,
        text_data: str | None = None,
        bytes_data: bytes | None = None,
    ) -> None:
        if self.device is None:
            return
        try:
            if bytes_data is not None:
                await self._on_binary(bytes_data)
            elif text_data is not None:
                await self._on_message(protocol.loads(text_data))
        except protocol.ProtocolError as exc:
            logger.warning(
                "Protocol error from Windows agent %s: %s",
                self.device.pk,
                exc,
            )
            await self._close(protocol.CLOSE_PROTOCOL_ERROR, str(exc)[:100])

    async def _send(self, message: dict[str, Any]) -> None:
        await self.send(text_data=protocol.dumps(message))

    async def _on_message(self, message: dict[str, Any]) -> None:
        kind = message["type"]
        body = message["body"]
        if not self.ready:
            if kind != protocol.HELLO:
                raise protocol.ProtocolError(f"{kind} before hello")
            await self._on_hello(message)
            return
        if kind == protocol.HELLO:
            raise protocol.ProtocolError("second hello")
        if kind == protocol.HEARTBEAT:
            await self._on_heartbeat(message)
        elif kind == protocol.SHARES_CHANGED:
            await self._on_shares_changed(message)
        elif kind == protocol.CHANGES_AVAILABLE:
            share_id = body.get("share_id")
            if isinstance(share_id, str):
                await database_sync_to_async(notifications.changes_available)(
                    self.device.pk,
                    share_id,
                )
        elif kind == protocol.ROTATE_ACK:
            if self.rotation_id and message.get("reply_to") == self.rotation_id:
                await database_sync_to_async(services.finish_rotation)(self.device)
                self.rotation_id = None
                logger.info("Windows agent %s stored its new token", self.device.pk)
        elif kind == protocol.ERROR and message.get("reply_to") == self.rotation_id:
            logger.warning(
                "Windows agent %s refused the token rotation",
                self.device.pk,
            )
            self.rotation_id = None
        else:
            await self._route_reply(message)

    async def _on_hello(self, message: dict[str, Any]) -> None:
        body = message["body"]
        versions = body.get("protocol")
        if not isinstance(versions, list) or not set(versions) & set(
            conf.PROTOCOL_VERSIONS,
        ):
            logger.warning(
                "Windows agent %s speaks no supported protocol version (%s)",
                self.device.pk,
                versions,
            )
            await database_sync_to_async(services.mark_update_required)(
                self.device,
                body,
            )
            await self._close(protocol.CLOSE_UNSUPPORTED_VERSION, "update required")
            return
        streams = body.get("max_parallel_streams")
        if isinstance(streams, int) and 1 <= streams <= 64:
            self.max_streams = streams
        await database_sync_to_async(services.mark_connected)(self.device, body)
        previous = await database_sync_to_async(presence.register)(
            self.device.pk,
            self.channel_name,
        )
        if previous:
            logger.info(
                "Windows agent %s reconnected, closing the old connection",
                self.device.pk,
            )
            await self._notify(
                previous,
                {"type": presence.CLOSE_MESSAGE, "code": protocol.CLOSE_REPLACED},
            )
        self.ready = True
        self.last_heartbeat = time.monotonic()
        welcome = await database_sync_to_async(self._welcome_body)()
        await self._send(
            protocol.envelope(protocol.WELCOME, welcome, reply_to=message["id"]),
        )
        self.tasks.append(asyncio.ensure_future(self._heartbeat_watchdog()))
        logger.info("Windows agent %s connected", self.device.pk)
        await self._maybe_rotate()
        await database_sync_to_async(notifications.connected)(self.device)

    def _welcome_body(self) -> dict[str, Any]:
        from paperless.version import __full_version_str__

        return {
            "protocol": max(conf.PROTOCOL_VERSIONS),
            "server_version": __full_version_str__,
            "heartbeat_interval": conf.heartbeat_interval(),
            "shares": services.share_states(self.device),
            "hints": services.share_hints(self.device),
        }

    async def _maybe_rotate(self) -> None:
        due = self.used_previous_token or await database_sync_to_async(
            services.rotation_due,
        )(
            self.device,
        )
        if not due:
            return
        token, valid_until = await database_sync_to_async(services.begin_rotation)(
            self.device,
            grace=ROTATION_GRACE,
            agent_has_previous=self.used_previous_token,
        )
        message = protocol.envelope(
            protocol.ROTATE_TOKEN,
            {"token": token, "old_valid_until": valid_until.isoformat()},
        )
        self.rotation_id = message["id"]
        self.used_previous_token = False
        await self._send(message)
        logger.info("Started rotation for Windows agent %s", self.device.pk)

    async def _on_heartbeat(self, message: dict[str, Any]) -> None:
        body = message["body"]
        self.last_heartbeat = time.monotonic()
        self.paused = body.get("paused") is True
        still_ours = await database_sync_to_async(presence.touch)(
            self.device.pk,
            self.channel_name,
            paused=self.paused,
        )
        if not still_ours:
            await self._close(protocol.CLOSE_REPLACED)
            return
        await database_sync_to_async(services.mark_heartbeat)(self.device.pk, body)
        await self._send(
            protocol.envelope(protocol.HEARTBEAT_ACK, reply_to=message["id"]),
        )

    async def _on_shares_changed(self, message: dict[str, Any]) -> None:
        shares = message["body"].get("shares")
        if not isinstance(shares, list):
            raise protocol.ProtocolError("shares_changed without shares")

        def update() -> dict[str, Any]:
            services.update_trash_folder(self.device, message["body"])
            services.update_shares(self.device, shares)
            return {
                "shares": services.share_states(self.device),
                "hints": services.share_hints(self.device),
            }

        body = await database_sync_to_async(update)()
        await self._send(
            protocol.envelope(protocol.SHARES_STATE, body, reply_to=message["id"]),
        )

    async def _route_reply(self, message: dict[str, Any]) -> None:
        kind = message["type"]
        request_id = message.get("reply_to")
        if request_id not in self.pending:
            request_id = self.stream_routes.get(protocol.stream_id_of(message) or "")
        if request_id is None or request_id not in self.pending:
            # late answer to a cancelled or timed-out request
            logger.debug("Dropping %s from Windows agent %s", kind, self.device.pk)
            return
        entry = self.pending[request_id]
        if kind == protocol.UPLOAD_READY:
            stream_id = message["body"].get("stream_id")
            if not isinstance(stream_id, str) or not stream_id:
                raise protocol.ProtocolError("upload_ready without stream_id")
            entry["stream_id"] = stream_id
            self.stream_routes[stream_id] = request_id
        await self._notify(
            entry["reply"],
            {"type": "agent.reply", "request_id": request_id, "message": message},
        )
        if kind not in protocol.INTERIM_REPLIES:
            self._forget(request_id)

    async def _on_binary(self, frame: bytes) -> None:
        if not self.ready:
            raise protocol.ProtocolError("binary frame before hello")
        stream_id, seq, payload = protocol.decode_chunk(frame)
        request_id = self.stream_routes.get(stream_id)
        entry = self.pending.get(request_id or "")
        if entry is None or entry["type"] != protocol.DOWNLOAD:
            logger.debug(
                "Dropping chunk of unknown stream from agent %s",
                self.device.pk,
            )
            return
        await self._notify(
            entry["reply"],
            {
                "type": "agent.chunk",
                "request_id": request_id,
                "seq": seq,
                "data": payload,
            },
        )

    def _forget(self, request_id: str) -> None:
        entry = self.pending.pop(request_id, None)
        if entry is None:
            return
        for stream_id in (request_id, entry.get("stream_id")):
            if stream_id and self.stream_routes.get(stream_id) == request_id:
                del self.stream_routes[stream_id]

    async def _notify(self, channel: str, event: dict[str, Any]) -> None:
        try:
            await self.channel_layer.send(channel, event)
        except Exception:  # channel full or gone: the requester times out
            logger.warning("Could not forward %s to %s", event.get("type"), channel)

    # ------------------------------------------------------------------
    # channel layer events from the bridge and the registry
    # ------------------------------------------------------------------

    async def agent_request(self, event: dict[str, Any]) -> None:
        message = event["message"]
        reply = event["reply"]
        request_id = message["id"]
        kind = message["type"]

        async def refuse(code: str, text: str, retry_after: int | None = None) -> None:
            await self._notify(
                reply,
                {
                    "type": "agent.reply",
                    "request_id": request_id,
                    "message": protocol.error(request_id, code, text, retry_after),
                },
            )

        if not self.ready:
            await self._notify(reply, {"type": "agent.gone", "request_id": request_id})
            return
        if kind not in protocol.SERVER_REQUESTS:
            await refuse(protocol.INVALID_REQUEST, f"{kind} cannot be sent to agents")
            return
        if kind in protocol.SHARE_REQUESTS:
            share_id = message["body"].get("share_id")
            access = await database_sync_to_async(services.share_access)(
                self.device.pk,
                str(share_id or ""),
            )
            if not access.enabled:
                await refuse(protocol.SHARE_UNKNOWN, "The share is not enabled")
                return
            if kind == protocol.UPLOAD and not access.uploads_allowed:
                await refuse(
                    protocol.UPLOAD_NOT_ALLOWED,
                    "Uploads are not allowed for this share",
                )
                return
            if kind in protocol.MOVE_REQUESTS and not await self._may_change(
                access,
                message,
            ):
                await refuse(
                    protocol.MODE_NOT_ALLOWED,
                    "The mode of the folder does not allow this",
                )
                return
        if self.paused and kind in {
            protocol.LIST,
            protocol.CHANGES,
            protocol.FIND_DELETED,
            *protocol.MOVE_REQUESTS,
        }:
            await refuse(protocol.BUSY, "The agent is paused", 60)
            return
        if kind in {protocol.DOWNLOAD, protocol.UPLOAD}:
            open_streams = sum(
                1
                for e in self.pending.values()
                if e["type"] in {protocol.DOWNLOAD, protocol.UPLOAD}
            )
            if open_streams >= self.max_streams:
                await refuse(protocol.BUSY, "Too many parallel streams", 5)
                return
        if request_id in self.pending:
            await refuse(protocol.INVALID_REQUEST, "Duplicate request id")
            return
        self.pending[request_id] = {"reply": reply, "type": kind}
        if kind == protocol.DOWNLOAD:
            self.stream_routes[request_id] = request_id
        await self._send(message)

    async def _may_change(
        self,
        access: services.ShareAccess,
        message: dict[str, Any],
    ) -> bool:
        """Whether the modes allow to move, delete or restore a file.

        Another folder the file goes to only has to accept new files.
        """
        body = message["body"]
        if message["type"] == protocol.DELETE:
            return {
                protocol.REASON_UNDO_UPLOAD: access.uploads_allowed,
                protocol.REASON_MOVED: access.may_move,
                protocol.REASON_IDENTICAL: access.may_move,
                protocol.REASON_DOCUMENT: access.may_delete,
            }.get(str(body.get("reason")), False)
        if message["type"] == protocol.PURGE:
            return access.may_delete
        if message["type"] == protocol.RESTORE:
            return access.may_move
        target_share_id = body.get("target_share_id")
        if not access.may_move or target_share_id in {None, body["share_id"]}:
            return access.may_move
        target = await database_sync_to_async(services.share_access)(
            self.device.pk,
            str(target_share_id),
        )
        return target.uploads_allowed

    async def agent_send(self, event: dict[str, Any]) -> None:
        """Stream control from a requester (credit, cancel, end of upload)."""
        message = event["message"]
        request_id = event.get("request_id")
        entry = self.pending.get(request_id or "")
        if entry is None or message.get("type") not in protocol.SERVER_STREAM_MESSAGES:
            return
        if message["type"] == protocol.STREAM_CANCEL:
            self._forget(request_id)
        await self._send(message)

    async def agent_binary(self, event: dict[str, Any]) -> None:
        """Upload data from a requester."""
        entry = self.pending.get(event.get("request_id") or "")
        data = event.get("data")
        if (
            entry is None
            or entry["type"] != protocol.UPLOAD
            or not isinstance(data, bytes)
        ):
            return
        stream_id, _seq, _payload = protocol.decode_chunk(data)
        if stream_id != entry.get("stream_id"):
            return
        await self.send(bytes_data=data)

    async def agent_release(self, event: dict[str, Any]) -> None:
        """The requester gave up (timeout, closed stream)."""
        self._forget(event.get("request_id") or "")

    async def agent_states(self, event: dict[str, Any]) -> None:
        """Share states changed on the server: tell the agent (unsolicited
        ``shares_state``, no ``reply_to``)."""
        if not self.ready:
            return

        def states() -> dict[str, Any]:
            return {
                "shares": services.share_states(self.device),
                "hints": services.share_hints(self.device),
            }

        body = await database_sync_to_async(states)()
        await self._send(protocol.envelope(protocol.SHARES_STATE, body))

    async def agent_close(self, event: dict[str, Any]) -> None:
        code = int(event.get("code") or 1000)
        if event.get("revoked") and self.ready:
            with contextlib.suppress(Exception):
                await self._send(protocol.envelope(protocol.REVOKED))
        if code == protocol.CLOSE_REPLACED:
            # the new connection owns the registry entry now
            self.ready = False
            for request_id, entry in list(self.pending.items()):
                await self._notify(
                    entry["reply"],
                    {"type": "agent.gone", "request_id": request_id},
                )
            self.pending = {}
        await self._close(code)


def protocol_subprotocol() -> str:
    return conf.SUBPROTOCOL
