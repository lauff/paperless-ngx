"""Which agent is connected where.

The registry lives in the Django cache (Redis in production, with paperless'
key prefix), so every web and worker process sees the same picture: device
→ channel name of the consumer that holds its WebSocket. Entries expire
after three missed heartbeats, so a connection that died without a close
frame (network loss, killed process) turns offline on its own. The
``online``/``last_seen`` fields of :class:`AgentDevice` mirror this for the
UI.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

from channels.layers import get_channel_layer
from django.core.cache import cache

from sources_windows_agent import conf
from sources_windows_agent.protocol import CLOSE_UNAUTHORIZED

logger = logging.getLogger("paperless.sources.windows_agent")


#: Channel layer message type a consumer handles to close its connection.
CLOSE_MESSAGE = "agent.close"
#: Ask the consumer to send the current share states (``shares_state``).
STATES_MESSAGE = "agent.states"


def _key(device_pk: int) -> str:
    return f"sources_agent:conn:{device_pk}"


def _ttl() -> int:
    return max(1, math.ceil(conf.offline_after().total_seconds()))


def register(device_pk: int, channel_name: str, *, paused: bool = False) -> str | None:
    """Record ``channel_name`` as the device's connection.

    Returns the channel name of a previous connection that must be closed
    (``4409``), or ``None``.
    """
    previous = connection(device_pk)
    now = time.time()
    cache.set(
        _key(device_pk),
        {"channel": channel_name, "since": now, "seen": now, "paused": paused},
        timeout=_ttl(),
    )
    old = previous.get("channel") if previous else None
    return old if old and old != channel_name else None


def touch(device_pk: int, channel_name: str, *, paused: bool | None = None) -> bool:
    """Refresh the entry on a heartbeat. ``False`` if another connection
    took over (the caller should close itself)."""
    entry = connection(device_pk)
    if entry is None or entry.get("channel") != channel_name:
        if entry is None:
            # expired after a long gap: register again
            register(device_pk, channel_name, paused=bool(paused))
            return True
        return False
    entry["seen"] = time.time()
    if paused is not None:
        entry["paused"] = paused
    cache.set(_key(device_pk), entry, timeout=_ttl())
    return True


def unregister(device_pk: int, channel_name: str) -> bool:
    """Remove the entry if it still belongs to ``channel_name``."""
    entry = connection(device_pk)
    if entry is not None and entry.get("channel") == channel_name:
        cache.delete(_key(device_pk))
        return True
    return False


def connection(device_pk: int) -> dict[str, Any] | None:
    entry = cache.get(_key(device_pk))
    return entry if isinstance(entry, dict) else None


def channel_for(device_pk: int) -> str | None:
    entry = connection(device_pk)
    return entry.get("channel") if entry else None


def is_online(device_pk: int) -> bool:
    return channel_for(device_pk) is not None


def is_paused(device_pk: int) -> bool:
    entry = connection(device_pk)
    return bool(entry and entry.get("paused"))


def _send(layer: Any, channel_name: str, event: dict[str, Any]) -> None:
    """Send ``event`` on the bridge's event loop.

    Called from synchronous code (views, services). Sending on the bridge
    loop, like every other request to an agent, keeps the channel layer on
    one loop per process; the in-memory layer of the tests is not thread
    safe across loops.
    """
    from sources_windows_agent import bridge

    bridge.LOOP.run(layer.send(channel_name, event), timeout=10)


def send_close(channel_name: str, code: int, *, revoked: bool = False) -> None:
    """Ask the consumer behind ``channel_name`` to close its WebSocket."""
    layer = get_channel_layer()
    if layer is None:  # pragma: no cover - channels always configured
        return
    _send(
        layer,
        channel_name,
        {"type": CLOSE_MESSAGE, "code": code, "revoked": revoked},
    )


def disconnect(device_pk: int, *, revoked: bool = False) -> None:
    """Close the device's connection, if any (revocation, removal)."""
    channel = channel_for(device_pk)
    if channel is None:
        return
    cache.delete(_key(device_pk))
    try:
        send_close(channel, CLOSE_UNAUTHORIZED if revoked else 1000, revoked=revoked)
    except Exception:  # pragma: no cover - best effort, the token is gone anyway
        logger.exception("Could not close the connection of agent %s", device_pk)


def push_states(device_pk: int) -> None:
    """Send the device the current share states and hints, if it is online.

    Called after an admin enabled or disabled a share, so the agent serves
    (or stops serving) it without reconnecting.
    """
    channel = channel_for(device_pk)
    if channel is None:
        return
    layer = get_channel_layer()
    if layer is None:  # pragma: no cover - channels always configured
        return
    try:
        _send(layer, channel, {"type": STATES_MESSAGE})
    except Exception:  # pragma: no cover - best effort, sent again on reconnect
        logger.exception("Could not send share states to agent %s", device_pk)
