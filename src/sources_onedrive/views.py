"""Public webhook endpoint for Graph change notifications (#30).

Mounted at ``/api/sources/onedrive/webhook/``. Graph calls it without user
credentials, so it authenticates notifications by their ``clientState``
(see :mod:`sources_onedrive.webhooks`). It never processes changes itself;
it only queues the drive's sync and answers within Graph's time limit.
"""

from __future__ import annotations

import json
import logging

from django.http import HttpRequest
from django.http import HttpResponse
from django.http import HttpResponseBadRequest
from django.http import HttpResponseForbidden
from django.http import HttpResponseNotAllowed
from django.views.decorators.csrf import csrf_exempt

from sources import conf as sources_conf
from sources.models import SourceDrive
from sources_onedrive import webhooks

logger = logging.getLogger("paperless.sources.onedrive")

MAX_VALIDATION_TOKEN = 1024
MAX_BODY = 1024 * 1024


@csrf_exempt
def webhook(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    token = request.GET.get("validationToken")
    if token is not None:
        # Subscription validation: echo the token as plain text within 10 s.
        if len(token) > MAX_VALIDATION_TOKEN:
            return HttpResponseBadRequest("validationToken too long")
        return HttpResponse(token, content_type="text/plain; charset=utf-8")
    try:
        drive_pk = int(request.GET.get("drive", ""))
    except ValueError:
        return HttpResponseBadRequest("missing drive")
    if len(request.body) > MAX_BODY:
        return HttpResponseBadRequest("payload too large")
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return HttpResponseBadRequest("invalid JSON")
    if not webhooks.valid_notifications(drive_pk, payload):
        logger.warning("Rejected OneDrive notification for drive %s", drive_pk)
        return HttpResponseForbidden("invalid clientState")
    active = SourceDrive.objects.filter(
        pk=drive_pk,
        active=True,
        account__adapter_type="onedrive",
    ).exists()
    if active and sources_conf.enabled():
        webhooks.queue_sync(drive_pk)
    # 202 also for inactive drives: Graph would otherwise retry for hours
    return HttpResponse(status=202)
