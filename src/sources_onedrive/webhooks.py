"""Graph change notifications (webhooks) for OneDrive/SharePoint drives (#30).

* One subscription per drive on ``/drives/{id}/root`` (``changeType``
  ``updated``), created and renewed by the hourly Celery task
  :func:`sources_onedrive.tasks.renew_subscriptions`. Graph allows at most
  ~29 days for drive items; subscriptions are renewed three days before
  they expire and recreated if Graph no longer knows them.
* The notification URL carries the drive's primary key
  (``?drive=<pk>``); ``clientState`` is an HMAC of it with the sources
  secret key, so the endpoint can verify notifications without storing
  secrets. Subscription ID and expiry are kept with the drive's tree mirror
  (``TreeStore`` metadata).
* A valid notification only queues the delta sync of the drive
  (:func:`queue_sync`, debounced); nothing is processed in the request.
  Polling (``PAPERLESS_SOURCES_SYNC_CRON``) stays active as a fallback.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlencode

from django.core.cache import cache

from sources import conf as sources_conf
from sources.exceptions import ItemNotFound
from sources_onedrive import conf
from sources_onedrive.client import GraphError

if TYPE_CHECKING:
    from sources_onedrive.adapter import OneDriveAdapter

logger = logging.getLogger("paperless.sources.onedrive")

#: Requested lifetime; Graph's maximum for drive items is 42300 minutes.
LIFETIME = timedelta(days=29)
RENEW_BEFORE = timedelta(days=3)
#: Notifications within this window trigger one sync.
DEBOUNCE_SECONDS = 5
META_KEY = "subscription"


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def client_state(drive_pk: int | str) -> str:
    """Secret value Graph echoes in every notification of a drive."""
    key = sources_conf.secret_key().encode()
    message = f"onedrive-webhook:{drive_pk}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_client_state(drive_pk: int | str, value: Any) -> bool:
    return isinstance(value, str) and hmac.compare_digest(
        value,
        client_state(drive_pk),
    )


def notification_url(drive_pk: int | str) -> str:
    base = conf.webhook_url()
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}{urlencode({'drive': drive_pk})}"


def load_state(adapter: OneDriveAdapter) -> dict[str, Any] | None:
    raw = adapter.store.get_meta(META_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("id") else None


def _save_state(adapter: OneDriveAdapter, data: dict[str, Any] | None) -> None:
    adapter.store.set_meta(META_KEY, json.dumps(data) if data else None)


def ensure_subscription(
    drive: Any,
    *,
    adapter: OneDriveAdapter | None = None,
    now: datetime | None = None,
) -> str:
    """Make sure ``drive`` has a valid subscription.

    Returns ``"disabled"`` (no webhook URL), ``"ok"``, ``"renewed"`` or
    ``"created"``. Raises adapter errors (``AuthExpired`` ...).
    """
    if not conf.webhook_url():
        return "disabled"
    adapter = adapter or drive.get_adapter()
    now = now or _now()
    url = notification_url(drive.pk)
    state = load_state(adapter)
    if state is not None and state.get("url") != url:
        remove_subscription(drive, adapter=adapter)
        state = None
    if state is not None:
        expires = _parse(state.get("expires"))
        if expires is not None and expires - now > RENEW_BEFORE:
            return "ok"
        new_expiry = now + LIFETIME
        try:
            adapter.client.request(
                "PATCH",
                f"/subscriptions/{state['id']}",
                json={"expirationDateTime": _iso(new_expiry)},
            )
        except (ItemNotFound, GraphError) as exc:
            logger.info(
                "Renewing subscription of drive %s failed (%s), recreating",
                drive.pk,
                exc,
            )
        else:
            _save_state(adapter, {**state, "expires": _iso(new_expiry)})
            return "renewed"
    expiry = now + LIFETIME
    created = adapter.client.request(
        "POST",
        "/subscriptions",
        json={
            "changeType": "updated",
            "notificationUrl": url,
            "resource": f"/drives/{adapter.drive_id}/root",
            "expirationDateTime": _iso(expiry),
            "clientState": client_state(drive.pk),
        },
    ).json()
    _save_state(
        adapter,
        {
            "id": created["id"],
            "expires": created.get("expirationDateTime") or _iso(expiry),
            "url": url,
        },
    )
    logger.info("Created change notification subscription for drive %s", drive.pk)
    return "created"


def remove_subscription(drive: Any, *, adapter: OneDriveAdapter | None = None) -> bool:
    """Cancel the drive's subscription (drive inactive, URL changed).

    Ends the *notification subscription* only; no file is touched.
    """
    adapter = adapter or drive.get_adapter()
    state = load_state(adapter)
    if state is None:
        return False
    try:
        adapter.client.request("DELETE", f"/subscriptions/{state['id']}")
    except (ItemNotFound, GraphError) as exc:
        logger.info("Subscription of drive %s already gone: %s", drive.pk, exc)
    _save_state(adapter, None)
    return True


def queue_sync(drive_pk: int) -> bool:
    """Queue a sync of the drive, at most once per debounce window."""
    if not cache.add(f"sources-onedrive-webhook-{drive_pk}", 1, DEBOUNCE_SECONDS):
        return False
    from sources.tasks import sync_drive

    sync_drive.apply_async(
        args=[drive_pk],
        countdown=DEBOUNCE_SECONDS,
        headers={"trigger_source": "webhook"},
    )
    return True


def valid_notifications(
    drive_pk: int,
    payload: Any,
) -> list[dict[str, Any]]:
    """Notifications of ``payload`` that carry the drive's client state."""
    if not isinstance(payload, dict) or not isinstance(payload.get("value"), list):
        return []
    return [
        n
        for n in payload["value"]
        if isinstance(n, dict) and verify_client_state(drive_pk, n.get("clientState"))
    ]
