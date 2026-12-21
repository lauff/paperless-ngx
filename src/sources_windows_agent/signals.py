"""Keep share states consistent with their drives."""

from __future__ import annotations

from typing import Any

from django.db import transaction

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


def device_deleted(sender: Any, instance: Any, **kwargs: Any) -> None:
    """A PC removed with its account (``DELETE accounts/{id}/``) loses its
    connection at once, not only at its next reconnect."""
    from sources_windows_agent import presence

    device_pk = instance.pk
    transaction.on_commit(lambda: presence.disconnect(device_pk, revoked=True))
