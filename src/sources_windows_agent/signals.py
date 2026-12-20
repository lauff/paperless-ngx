"""Keep share states consistent with their drives."""

from __future__ import annotations

from typing import Any

from sources_windows_agent.models import AgentShare


def drive_deleted(sender: Any, instance: Any, **kwargs: Any) -> None:
    """A drive removed through ``drives/`` leaves its share disabled
    (``SET_NULL`` already cleared the link)."""
    AgentShare.objects.filter(
        drive__isnull=True,
        state=AgentShare.State.ENABLED,
    ).filter(
        device__account_id=instance.account_id,
        share_id=instance.external_id,
    ).update(state=AgentShare.State.DISABLED)
