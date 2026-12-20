from __future__ import annotations

from typing import TYPE_CHECKING

from drf_spectacular.utils import extend_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from sources import conf
from sources.serialisers import SourcesStatusSerializer

if TYPE_CHECKING:
    from rest_framework.request import Request


class SourcesStatusView(APIView):
    """Report whether the index-only sources feature is enabled."""

    permission_classes = (IsAuthenticated,)
    serializer_class = SourcesStatusSerializer

    @extend_schema(responses=SourcesStatusSerializer)
    def get(self, request: Request) -> Response:
        return Response(SourcesStatusSerializer({"enabled": conf.enabled()}).data)
