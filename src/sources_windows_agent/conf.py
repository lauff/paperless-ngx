"""Resolved settings of the Windows agent adapter (``PAPERLESS_SOURCES_AGENT_*``)."""

from __future__ import annotations

import datetime

from django.conf import settings

#: Adapter type key of agent accounts.
ADAPTER_TYPE = "windows_agent"
#: WebSocket subprotocol of protocol version 1.
SUBPROTOCOL = "paperless-agent.v1"
#: Protocol major versions this server speaks.
PROTOCOL_VERSIONS = (1,)
#: Path of the agent endpoint (also in ``paperless.urls.websocket_urlpatterns``).
WS_PATH = "/ws/sources/agent/"


def heartbeat_interval() -> int:
    return max(5, int(getattr(settings, "SOURCES_AGENT_HEARTBEAT_INTERVAL", 30)))


def request_timeout() -> float:
    return float(max(1, int(getattr(settings, "SOURCES_AGENT_REQUEST_TIMEOUT", 30))))


def stream_timeout() -> float:
    return float(max(1, int(getattr(settings, "SOURCES_AGENT_STREAM_TIMEOUT", 60))))


def allow_insecure() -> bool:
    return bool(getattr(settings, "SOURCES_AGENT_ALLOW_INSECURE", False))


def token_rotation_age() -> datetime.timedelta | None:
    days = int(getattr(settings, "SOURCES_AGENT_TOKEN_ROTATION_DAYS", 30) or 0)
    return datetime.timedelta(days=days) if days > 0 else None


def pairing_code_lifetime() -> datetime.timedelta:
    minutes = int(getattr(settings, "SOURCES_AGENT_PAIRING_CODE_MINUTES", 10) or 10)
    return datetime.timedelta(minutes=max(1, minutes))


def max_connects_per_minute() -> int:
    return max(1, int(getattr(settings, "SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE", 30)))


def offline_after() -> datetime.timedelta:
    """A device without heartbeat for this long counts as offline."""
    return datetime.timedelta(seconds=3 * heartbeat_interval())


def public_base_url() -> str | None:
    """``PAPERLESS_URL`` without trailing slash, if configured."""
    url = getattr(settings, "PAPERLESS_URL", None)
    return url.rstrip("/") if url else None
