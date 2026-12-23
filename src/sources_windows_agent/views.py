"""Views of ``/api/sources/agent/`` (#89).

* ``pairing-codes/`` (admin): create a pairing code, poll whether it was used.
* ``pair/`` (no session, rate limited): the agent exchanges a code for a
  device token.
* ``devices/`` (admin): list, rename, revoke paired PCs.
* ``shares/`` (admin): enable or disable shared folders.

Nothing here touches files on the PC.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from drf_spectacular.utils import extend_schema
from drf_spectacular.utils import extend_schema_view
from rest_framework import mixins
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import Throttled
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from sources.serialisers import SourceDriveSerializer
from sources.serialisers import validate_rule_specs
from sources.views import Conflict
from sources.views import IsSourcesAdmin
from sources_windows_agent import conf
from sources_windows_agent import services
from sources_windows_agent import tokens
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare
from sources_windows_agent.models import PairingCode
from sources_windows_agent.serialisers import AgentDeviceSerializer
from sources_windows_agent.serialisers import AgentShareSerializer
from sources_windows_agent.serialisers import EnableShareSerializer
from sources_windows_agent.serialisers import PairingCodeSerializer
from sources_windows_agent.serialisers import PairRequestSerializer
from sources_windows_agent.serialisers import PairResponseSerializer

if TYPE_CHECKING:
    from rest_framework.request import Request

logger = logging.getLogger("paperless.sources.windows_agent")


def _base_url(request: Request) -> str:
    return conf.public_base_url() or request.build_absolute_uri("/").rstrip("/")


def ws_url(request: Request) -> str:
    """WebSocket URL of the agent endpoint on the same origin as the API.

    ``https`` becomes ``wss``; plain ``http`` (development only) the
    unencrypted variant, which the endpoint refuses unless
    ``PAPERLESS_SOURCES_AGENT_ALLOW_INSECURE`` is set.
    """
    parts = urlsplit(_base_url(request))
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit(
        (scheme, parts.netloc, parts.path.rstrip("/") + conf.WS_PATH, "", ""),
    )


def pair_url(request: Request, code: str) -> str:
    return f"{_base_url(request)}/#pair={tokens.format_pairing_code(code)}"


def being_removed() -> Conflict:
    return Conflict(
        detail={
            "detail": _("The PC or folder is being removed. Please try again later."),
            "code": "removing",
        },
    )


class PairingCodeViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Pairing codes. The code itself is only in the answer of ``POST``."""

    queryset = PairingCode.objects.all()
    serializer_class = PairingCodeSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = None

    @extend_schema(request=None, responses={201: PairingCodeSerializer})
    def create(self, request: Request, *args, **kwargs) -> Response:
        new = services.create_pairing_code(request.user)
        data = PairingCodeSerializer(new.record).data
        data["code"] = new.display
        data["pair_url"] = pair_url(request, new.code)
        return Response(data, status=status.HTTP_201_CREATED)


class PairView(APIView):
    """The agent exchanges a pairing code for a device token.

    No session or API token: the code is the credential. Wrong codes are
    rate limited per client IP.
    """

    authentication_classes = ()
    permission_classes = (AllowAny,)

    @extend_schema(
        request=PairRequestSerializer,
        responses={201: PairResponseSerializer},
    )
    def post(self, request: Request) -> Response:
        ip = request.META.get("REMOTE_ADDR") or "unknown"
        serializer = PairRequestSerializer(data=request.data)
        if not serializer.is_valid():
            services.record_pair_failure(ip)
            raise ValidationError(serializer.errors)
        data = serializer.validated_data
        try:
            result = services.pair(
                code=data["code"],
                device_id=data["device_id"],
                device_name=data["device_name"],
                agent_version=data["agent_version"],
                ip=ip,
            )
        except services.PairingRateLimited as exc:
            raise Throttled(wait=exc.retry_after) from exc
        except services.BeingRemoved as exc:
            raise being_removed() from exc
        except services.PairingError as exc:
            raise ValidationError(
                {
                    "code": [_("The pairing code is wrong, expired or already used.")],
                },
            ) from exc
        return Response(
            PairResponseSerializer(
                {
                    "device_token": result.token,
                    "device": result.device.pk,
                    "ws_url": ws_url(request),
                },
            ).data,
            status=status.HTTP_201_CREATED,
        )


class AgentDeviceViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Paired PCs. Remove one (with its drives) through ``accounts/``."""

    queryset = AgentDevice.objects.select_related("account__owner").prefetch_related(
        "shares__drive",
    )
    serializer_class = AgentDeviceSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = None
    http_method_names = ("get", "patch", "post", "head", "options")

    @extend_schema(request=None, responses=AgentDeviceSerializer)
    @action(detail=True, methods=["post"])
    def revoke(self, request: Request, pk: str | None = None) -> Response:
        """Invalidate the device token and close the connection. Drives and
        documents stay; the PC must be paired again."""
        device = self.get_object()
        services.revoke(device)
        return Response(AgentDeviceSerializer(device).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[OpenApiParameter("device", OpenApiTypes.INT, required=False)],
    ),
)
class AgentShareViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Folders shared by agents. New ones are ``pending`` until enabled."""

    serializer_class = AgentShareSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = None

    def get_queryset(self):
        qs = AgentShare.objects.select_related("device__account", "drive")
        device = self.request.query_params.get("device")
        if device:
            qs = qs.filter(device_id=device)
        return qs

    @extend_schema(request=EnableShareSerializer, responses=SourceDriveSerializer)
    @action(detail=True, methods=["post"])
    def enable(self, request: Request, pk: str | None = None) -> Response:
        """Index the folder: creates its source (drive) and starts a sync."""
        share = self.get_object()
        serializer = EnableShareSerializer(
            data=request.data,
            context={"share": share},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if share.device.is_revoked:
            raise Conflict(
                detail={"detail": _("The PC was removed."), "code": "revoked"},
            )
        rules = data.get("rules")
        if rules is not None and share.drive is None:
            from sources.models import SourceDrive

            unsaved = SourceDrive(
                account=share.device.account,
                external_id=share.share_id,
                root_path="/",
            )
            unsaved._agent_share = share
            validate_rule_specs(unsaved, rules)
        try:
            drive = services.enable_share(
                share,
                name=data.get("name"),
                short_name=data.get("short_name"),
                rules=rules,
            )
        except services.BeingRemoved as exc:
            raise being_removed() from exc
        except services.ShareMissing as exc:
            raise Conflict(
                detail={
                    "detail": _("The PC no longer shares this folder."),
                    "code": "share_missing",
                },
            ) from exc
        drive = (
            type(drive)
            .objects.select_related("account", "sync_state")
            .get(
                pk=drive.pk,
            )
        )
        return Response(SourceDriveSerializer(drive).data)

    @extend_schema(request=None, responses=AgentShareSerializer)
    @action(detail=True, methods=["post"])
    def disable(self, request: Request, pk: str | None = None) -> Response:
        """Stop indexing the folder. Its documents stay in Paperless."""
        share = self.get_object()
        services.disable_share(share)
        share = get_object_or_404(self.get_queryset(), pk=share.pk)
        return Response(AgentShareSerializer(share).data)
