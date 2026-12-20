"""Resolved settings of the local folder adapter.

Read at call time (not import time), so tests can override them with the
``settings`` fixture. The environment variables are defined in
``paperless/settings/sources.py`` and documented in ``_fork/ADAPTER.md``.
"""

from __future__ import annotations

from django.conf import settings


def watch_enabled() -> bool:
    """Whether the watcher reacts to changes in local folders."""
    return bool(getattr(settings, "SOURCES_LOCAL_WATCH", True))


def force_polling() -> bool:
    """Poll every local folder instead of using file system events."""
    return bool(getattr(settings, "SOURCES_LOCAL_POLLING", False))


def polling_interval() -> float:
    """Seconds between two polls of a polled folder (at least one)."""
    value = getattr(settings, "SOURCES_LOCAL_POLLING_INTERVAL", 30)
    return max(1.0, float(30 if value is None else value))


def debounce() -> float:
    """Quiet seconds (with stable file sizes) before a sync is queued."""
    value = getattr(settings, "SOURCES_LOCAL_DEBOUNCE", 3)
    return max(0.0, float(3 if value is None else value))
