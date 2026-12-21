"""Shared HTTP client for all Microsoft Graph calls of one account.

* Injects the access token (:class:`~sources_onedrive.oauth.TokenManager`)
  and refreshes it once on HTTP 401.
* Retries HTTP 429/500/502/503/504 and network errors with ``Retry-After``
  or exponential backoff. After ``PAPERLESS_SOURCES_ONEDRIVE_MAX_RETRIES``
  attempts, or when Graph asks to wait longer than
  ``PAPERLESS_SOURCES_ONEDRIVE_MAX_RETRY_WAIT`` seconds, it raises
  :class:`~sources.exceptions.Throttled` so the Celery task retries later
  instead of blocking a worker.
* Shares throttling across all callers of one account: a 429/503 with a
  wait is recorded in the Django cache (Redis in production, so it reaches
  the web server and every Celery worker). Until it has passed, no caller
  sends Graph requests for that account; background callers wait (up to
  ``MAX_RETRY_WAIT``), interactive callers (``interactive=True``, e.g. the
  rule preview) get :class:`~sources.exceptions.Throttled` at once.
* Limits parallel Graph calls per account and process
  (``PAPERLESS_SOURCES_ONEDRIVE_MAX_CONCURRENCY``).
* Maps Graph errors to the shared adapter errors (``ItemNotFound``,
  ``AuthExpired``, ``SourceUnavailable``) and 410 to :class:`ResyncRequired`.
* Follows ``@odata.nextLink`` paging (:meth:`GraphClient.paginate`).
* The token is only ever sent to ``graph.microsoft.com``, never to the
  pre-authenticated download and upload URLs. Logs contain neither tokens
  nor query strings.
"""

from __future__ import annotations

import email.utils
import logging
import threading
import time
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

import httpx
from django.core.cache import cache

from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceError
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources_onedrive import conf
from sources_onedrive.oauth import TokenManager

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

logger = logging.getLogger("paperless.sources.onedrive")

GRAPH_HOST = "graph.microsoft.com"
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
BACKOFF_BASE = 1.0
BACKOFF_MAX = 60.0


class ResyncRequired(SourceError):
    """HTTP 410: the delta token expired, a full listing is needed."""


class GraphError(SourceUnavailable):
    """Any other Graph error. ``code`` is Graph's error code."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        self.status = status
        self.code = code
        super().__init__(f"Graph error {status} {code}: {message}".rstrip(": "))


_semaphores: dict[Any, threading.BoundedSemaphore] = {}
_semaphores_guard = threading.Lock()


def _semaphore(key: Any) -> threading.BoundedSemaphore:
    with _semaphores_guard:
        sem = _semaphores.get(key)
        if sem is None:
            sem = threading.BoundedSemaphore(conf.max_concurrency())
            _semaphores[key] = sem
        return sem


THROTTLE_KEY = "sources-onedrive-throttle-{}"


def throttled_until(key: Any) -> float:
    """Unix time until which Graph asked to pause the account (0 = not)."""
    try:
        value = cache.get(THROTTLE_KEY.format(key))
    except Exception:  # cache unreachable: fall back to per-caller retries
        return 0.0
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def record_throttle(key: Any, wait: float, *, now: float | None = None) -> float:
    """Pause all callers of the account for ``wait`` seconds. Returns the
    (possibly later) time until which the account is paused."""
    now = time.time() if now is None else now
    until = max(now + max(0.0, wait), throttled_until(key))
    try:
        cache.set(THROTTLE_KEY.format(key), until, timeout=int(wait) + 5)
    except Exception:  # cache unreachable
        logger.debug("Could not record throttling in the cache", exc_info=True)
    return until


def parse_retry_after(value: str | None) -> float | None:
    """``Retry-After`` as seconds (delta seconds or an HTTP date)."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def error_of(response: httpx.Response) -> tuple[str, str]:
    """Graph error code and message of a response."""
    try:
        body = response.json()
    except ValueError:
        return f"http{response.status_code}", ""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("code", "")), str(error.get("message", ""))
    return f"http{response.status_code}", ""


def _where(url: httpx.URL) -> str:
    # Never log query strings (delta tokens) or paths of pre-authenticated URLs.
    if url.host == GRAPH_HOST:
        return url.path
    return url.host


class GraphClient:
    """Graph client bound to one account. Use as a context manager or call
    :meth:`close`."""

    def __init__(
        self,
        account: Any,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        interactive: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.account = account
        self.interactive = interactive
        self.clock = clock
        self.tokens = TokenManager(account, transport=transport)
        self.sleep = sleep
        self._http = httpx.Client(
            transport=transport,
            timeout=conf.timeout(),
            follow_redirects=False,
            headers={"User-Agent": "paperless-ngx-sources"},
        )
        self._key = getattr(account, "pk", None) or id(account)

    def __enter__(self) -> GraphClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------

    @staticmethod
    def url(path_or_url: str) -> str:
        if path_or_url.startswith(("https://", "http://")):
            return path_or_url
        return conf.GRAPH_URL + path_or_url

    def _wait_for_gate(self, method: str, url: httpx.URL, waited_until: float) -> float:
        """Honor a pause recorded by any caller of this account.

        Returns the time this caller has now waited until. Raises
        :class:`Throttled` for interactive callers and for pauses longer
        than ``MAX_RETRY_WAIT``.
        """
        until = throttled_until(self._key)
        if until <= waited_until:
            return waited_until
        remaining = until - self.clock()
        if remaining <= 0:
            return waited_until
        if self.interactive or remaining > conf.max_retry_wait():
            msg = "Microsoft Graph asked to pause requests of this account"
            raise Throttled(remaining, msg)
        logger.info(
            "Graph %s %s paused for %.1fs (account throttled)",
            method,
            _where(url),
            remaining,
        )
        self.sleep(remaining)
        return until

    def _backoff(self, attempt: int) -> float:
        return min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (attempt - 1)))

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        not_found_ok: bool = False,
    ) -> httpx.Response:
        """Send a request with retries and error mapping.

        Returns the response for 2xx/3xx. ``not_found_ok`` returns 404
        responses instead of raising ``ItemNotFound``.
        """
        url = httpx.URL(self.url(path_or_url))
        authenticated = url.host == GRAPH_HOST
        attempts = conf.max_retries()
        refreshed = False
        token: str | None = None
        attempt = 0
        waited_until = 0.0
        while True:
            attempt += 1
            if authenticated:
                waited_until = self._wait_for_gate(method, url, waited_until)
            send_headers = dict(headers or {})
            if authenticated:
                token = self.tokens.access_token() if token is None else token
                send_headers["Authorization"] = f"Bearer {token}"
            try:
                with _semaphore(self._key):
                    response = self._http.request(
                        method,
                        url,
                        params=params,
                        json=json,
                        content=content,
                        headers=send_headers,
                    )
            except httpx.TransportError as exc:
                if attempt >= attempts:
                    msg = f"Microsoft Graph is not reachable: {type(exc).__name__}"
                    raise SourceUnavailable(msg) from exc
                wait = self._backoff(attempt)
                logger.info(
                    "Graph %s %s failed (%s), retry in %.1fs",
                    method,
                    _where(url),
                    type(exc).__name__,
                    wait,
                )
                self.sleep(wait)
                continue
            status = response.status_code
            logger.debug("Graph %s %s -> %s", method, _where(url), status)
            if status == 401 and authenticated:
                if refreshed:
                    msg = "Microsoft Graph rejected the access token; sign in again."
                    raise AuthExpired(msg)
                refreshed = True
                token = self.tokens.refresh(stale=token)
                attempt -= 1  # a token refresh is not a failed attempt
                continue
            if status in RETRY_STATUS:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                wait = (
                    retry_after if retry_after is not None else self._backoff(attempt)
                )
                if authenticated and (status == 429 or retry_after is not None):
                    # every caller of this account pauses, not only this one
                    now = self.clock()
                    record_throttle(self._key, wait, now=now)
                    # the sleep below covers this caller's own pause only
                    waited_until = max(waited_until, now + wait)
                if (
                    attempt >= attempts
                    or wait > conf.max_retry_wait()
                    or (self.interactive and status == 429)
                ):
                    code, _ = error_of(response)
                    logger.warning(
                        "Graph %s %s throttled/unavailable (%s %s), giving up",
                        method,
                        _where(url),
                        status,
                        code,
                    )
                    raise Throttled(wait, f"Microsoft Graph: {status} {code}")
                logger.info(
                    "Graph %s %s -> %s, retry in %.1fs",
                    method,
                    _where(url),
                    status,
                    wait,
                )
                self.sleep(wait)
                continue
            if status < 400:
                return response
            if status == 404 and not_found_ok:
                return response
            self._raise(response)

    def _raise(self, response: httpx.Response) -> None:
        status = response.status_code
        code, message = error_of(response)
        if status == 404:
            raise ItemNotFound(message or code or "not found")
        if status == 410:
            raise ResyncRequired(code or "resyncRequired")
        if status == 401:
            raise AuthExpired(message or "unauthorized")
        raise GraphError(status, code, message)

    def get_json(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.request("GET", path_or_url, params=params).json()

    def paginate(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield ``value`` entries of all pages (``@odata.nextLink``)."""
        url: str | None = path_or_url
        count = 0
        while url:
            body = self.get_json(url, params=params)
            params = None  # the next link carries all parameters
            for entry in body.get("value", []):
                yield entry
                count += 1
                if limit is not None and count >= limit:
                    return
            url = body.get("@odata.nextLink")

    def stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ):
        """Open a streaming GET to a pre-authenticated URL (no token sent).

        Returns an ``httpx.Response`` that must be closed. Status codes are
        not checked here.
        """
        target = httpx.URL(url)
        if target.host == GRAPH_HOST:  # pragma: no cover - programming error
            msg = "stream() is only for pre-authenticated URLs"
            raise ValueError(msg)
        request = self._http.build_request("GET", target, headers=headers or {})
        try:
            return self._http.send(request, stream=True)
        except httpx.TransportError as exc:
            msg = f"Download not reachable: {type(exc).__name__}"
            raise SourceUnavailable(msg) from exc
