"""Answer 503 when a source is temporarily unavailable in plain Django views.

DRF views handle :class:`sources.access.SourceTemporarilyUnavailable` as an
``APIException`` themselves. Plain Django views (share links) would turn it
into a 500; this middleware answers 503 with ``Retry-After`` instead (#44).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.http import HttpResponse

from sources.access import SourceTemporarilyUnavailable

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest


class SourceUnavailableMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_exception(
        self,
        request: HttpRequest,
        exception: Exception,
    ) -> HttpResponse | None:
        if not isinstance(exception, SourceTemporarilyUnavailable):
            return None
        response = HttpResponse(
            str(exception.detail),
            status=503,
            content_type="text/plain; charset=utf-8",
        )
        response["Retry-After"] = str(exception.wait)
        return response
