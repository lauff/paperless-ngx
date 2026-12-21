"""Celery tasks of the OneDrive adapter."""

from __future__ import annotations

import logging
from collections import Counter

from celery import shared_task

from sources import conf as sources_conf
from sources.exceptions import SourceError
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources_onedrive import conf
from sources_onedrive import webhooks

logger = logging.getLogger("paperless.sources.onedrive")


@shared_task
def renew_subscriptions() -> dict[str, int]:
    """Create missing and renew expiring webhook subscriptions of all
    OneDrive drives; cancel those of inactive drives. Runs hourly."""
    counts: Counter[str] = Counter()
    if not sources_conf.enabled() or not conf.webhook_url():
        return dict(counts)
    drives = SourceDrive.objects.filter(
        account__adapter_type="onedrive",
    ).select_related(
        "account",
    )
    for drive in drives:
        adapter = drive.get_adapter()
        try:
            if drive.active and drive.account.status == SourceAccount.Status.OK:
                counts[webhooks.ensure_subscription(drive, adapter=adapter)] += 1
            elif webhooks.remove_subscription(drive, adapter=adapter):
                counts["removed"] += 1
        except SourceError as exc:
            counts["errors"] += 1
            logger.warning("Webhook subscription of drive %s failed: %s", drive.pk, exc)
        finally:
            adapter.close()
    return dict(counts)
