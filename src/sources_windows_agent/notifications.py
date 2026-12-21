"""Push notifications from agents trigger drive syncs (#87).

``changes_available`` queues one sync of the share's drive per debounce
window: the first notification queues a sync that runs at the end of the
window, later ones in the same window are covered by it. A burst of 1000
changes therefore costs one sync run (plus the regular polling run, which
stays as a fallback). After a (re)connect every enabled share is synced
once.
"""

from __future__ import annotations

import logging

from django.core.cache import cache

from sources import conf as sources_conf
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare

logger = logging.getLogger("paperless.sources.windows_agent")

#: Seconds between two push-triggered syncs of the same drive.
DEBOUNCE_SECONDS = 5


def _queue(drive_id: int, *, countdown: float) -> bool:
    if not sources_conf.enabled():
        return False
    if not cache.add(f"sources_agent:push:{drive_id}", 1, timeout=DEBOUNCE_SECONDS):
        return False
    from sources.tasks import sync_drive

    sync_drive.apply_async(
        args=[drive_id],
        countdown=countdown,
        headers={"trigger_source": "agent"},
    )
    return True


def changes_available(device_pk: int, share_id: str) -> bool:
    """Queue a sync of the share's drive (debounced). ``True`` if queued."""
    drive_id = (
        AgentShare.objects.filter(
            device_id=device_pk,
            share_id=share_id,
            state=AgentShare.State.ENABLED,
            drive__active=True,
        )
        .values_list("drive_id", flat=True)
        .first()
    )
    if drive_id is None:
        return False
    return _queue(drive_id, countdown=DEBOUNCE_SECONDS)


def connected(device: AgentDevice) -> int:
    """Sync every enabled share once after a (re)connect. Returns the count."""
    drive_ids = AgentShare.objects.filter(
        device=device,
        state=AgentShare.State.ENABLED,
        present=True,
        drive__active=True,
    ).values_list("drive_id", flat=True)
    return sum(_queue(drive_id, countdown=1) for drive_id in drive_ids)
