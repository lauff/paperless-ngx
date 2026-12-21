"""Graph HTTP client: auth, retries, throttling, paging, error mapping (#26)."""

from __future__ import annotations

import logging
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from email.utils import format_datetime
from typing import TYPE_CHECKING
from unittest import mock

import httpx
import pytest

from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources_onedrive.client import GraphClient
from sources_onedrive.client import GraphError
from sources_onedrive.client import ResyncRequired
from sources_onedrive.client import parse_retry_after
from sources_onedrive.client import record_throttle
from sources_onedrive.client import throttled_until

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from sources_onedrive.tests.fakes import MemoryAccount
    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import GraphMock


@pytest.fixture
def client(graph: GraphMock, ms_account: MemoryAccount, sleeps: list[float]):
    with GraphClient(ms_account, transport=graph.transport(), sleep=sleeps.append) as c:
        yield c


class TestAuth:
    def test_injects_token(self, client: GraphClient, graph: GraphMock) -> None:
        me = client.get_json("/me")
        assert me["userPrincipalName"] == "test@outlook.com"
        graph_calls = [r for r in graph.requests if r.url.host == "graph.microsoft.com"]
        assert graph_calls[0].headers["Authorization"].startswith("Bearer at-")

    def test_refreshes_once_on_401(
        self,
        client: GraphClient,
        graph: GraphMock,
        ms_account: MemoryAccount,
        sleeps: list[float],
    ) -> None:
        client.get_json("/me")
        first = ms_account.credentials["access_token"]
        graph.expire_access_tokens()
        assert client.get_json("/me")["id"]
        assert ms_account.credentials["access_token"] != first
        assert sleeps == []

    def test_persistent_401_raises_auth_expired(
        self,
        client: GraphClient,
        graph: GraphMock,
    ) -> None:
        graph.inject(401, times=5, match=r"/me$")
        with pytest.raises(AuthExpired):
            client.get_json("/me")

    def test_revoked_account(
        self,
        client: GraphClient,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        client.get_json("/me")
        graph.revoke(graph_account)
        with pytest.raises(AuthExpired):
            client.get_json("/me")

    def test_token_never_sent_to_other_hosts(
        self,
        client: GraphClient,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        graph_account.drive.create("/a.pdf", b"x")
        item = client.get_json("/me/drive/root:/a.pdf")
        response = client.stream(item["@microsoft.graph.downloadUrl"])
        try:
            assert response.status_code == 200
            assert response.read() == b"x"
        finally:
            response.close()
        download = graph.requests[-1]
        assert "Authorization" not in download.headers


def graph_calls(graph: GraphMock) -> list[httpx.Request]:
    return [r for r in graph.requests if r.url.host == "graph.microsoft.com"]


class FakeClock:
    """Wall clock that only moves when a client sleeps."""

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestSharedThrottling:
    """A 429 pauses every caller of the account, not only the one that got it
    (several syncs and previews hit Graph in parallel before)."""

    def make(
        self,
        graph: GraphMock,
        account: MemoryAccount,
        clock: FakeClock,
        *,
        interactive: bool = False,
    ) -> GraphClient:
        return GraphClient(
            account,
            transport=graph.transport(),
            sleep=clock.sleep,
            clock=clock,
            interactive=interactive,
        )

    def test_other_callers_wait_for_the_pause(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
        settings: Settings,
    ) -> None:
        settings.SOURCES_ONEDRIVE_MAX_RETRIES = 1
        clock = FakeClock()
        first = self.make(graph, ms_account, clock)
        graph.inject(429, times=1, retry_after=30)
        with pytest.raises(Throttled):
            first.get_json("/me")
        assert throttled_until(first._key) == pytest.approx(clock.now + 30)
        sent = len(graph_calls(graph))
        second = self.make(graph, ms_account, clock)
        assert second.get_json("/me")["id"]
        assert clock.sleeps == [pytest.approx(30)]
        assert len(graph_calls(graph)) == sent + 1  # nothing sent during the pause

    def test_own_retry_does_not_wait_twice(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        client = self.make(graph, ms_account, clock)
        graph.inject(429, times=1, retry_after=7)
        client.get_json("/me")
        assert clock.sleeps == [7.0]

    def test_longer_pause_of_another_caller_is_honored(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        client = self.make(graph, ms_account, clock)
        graph.inject(429, times=1, retry_after=5)

        def other_caller_throttled(request: httpx.Request, response: httpx.Response):
            if response.status_code == 429:
                record_throttle(client._key, 50, now=clock.now)
            return response

        graph.hooks.append(other_caller_throttled)
        client.get_json("/me")
        assert sum(clock.sleeps) == pytest.approx(50)

    def test_interactive_caller_fails_fast_during_pause(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        background = self.make(graph, ms_account, clock)
        record_throttle(background._key, 40, now=clock.now)
        preview = self.make(graph, ms_account, clock, interactive=True)
        with pytest.raises(Throttled) as info:
            preview.get_json("/me")
        assert info.value.retry_after == pytest.approx(40)
        assert clock.sleeps == []
        assert graph_calls(graph) == []

    def test_interactive_caller_does_not_retry_429(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        preview = self.make(graph, ms_account, clock, interactive=True)
        graph.inject(429, times=1, retry_after=10)
        with pytest.raises(Throttled) as info:
            preview.get_json("/me")
        assert info.value.retry_after == 10
        assert clock.sleeps == []
        # and the pause applies to the background sync too
        assert throttled_until(preview._key) == pytest.approx(clock.now + 10)

    def test_pause_longer_than_max_wait_raises(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        client = self.make(graph, ms_account, clock)
        record_throttle(client._key, 600, now=clock.now)
        with pytest.raises(Throttled) as info:
            client.get_json("/me")
        assert info.value.retry_after == pytest.approx(600)
        assert graph_calls(graph) == []

    def test_expired_pause_is_ignored(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        client = self.make(graph, ms_account, clock)
        record_throttle(client._key, 5, now=clock.now - 10)
        client.get_json("/me")
        assert clock.sleeps == []

    def test_pause_is_per_account(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
        ms_business_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        record_throttle(
            self.make(graph, ms_account, clock)._key,
            60,
            now=clock.now,
        )
        other = self.make(graph, ms_business_account, clock, interactive=True)
        assert other.get_json("/me")["id"]

    def test_unreachable_cache_falls_back_to_own_retries(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
    ) -> None:
        clock = FakeClock()
        client = self.make(graph, ms_account, clock)
        graph.inject(429, times=1, retry_after=3)
        with (
            mock.patch(
                "sources_onedrive.client.cache.get",
                side_effect=ConnectionError("redis down"),
            ),
            mock.patch(
                "sources_onedrive.client.cache.set",
                side_effect=ConnectionError("redis down"),
            ),
        ):
            assert client.get_json("/me")["id"]
        assert clock.sleeps == [3.0]


class TestRetries:
    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
    def test_retries_transient_errors(
        self,
        client: GraphClient,
        graph: GraphMock,
        sleeps: list[float],
        status: int,
    ) -> None:
        graph.inject(status, times=2)
        assert client.get_json("/me")["id"]
        assert sleeps == [1.0, 2.0]

    def test_honors_retry_after(
        self,
        client: GraphClient,
        graph: GraphMock,
        sleeps: list[float],
    ) -> None:
        graph.inject(429, times=2, retry_after=7)
        client.get_json("/me")
        assert sleeps == [7.0, 7.0]

    def test_gives_up_with_throttled(
        self,
        client: GraphClient,
        graph: GraphMock,
        sleeps: list[float],
    ) -> None:
        graph.inject(429, times=10, retry_after=3)
        with pytest.raises(Throttled) as info:
            client.get_json("/me")
        assert info.value.retry_after == 3
        assert len(sleeps) == 3  # 4 attempts

    def test_long_retry_after_raises_immediately(
        self,
        client: GraphClient,
        graph: GraphMock,
        sleeps: list[float],
    ) -> None:
        graph.inject(503, times=1, retry_after=600)
        with pytest.raises(Throttled) as info:
            client.get_json("/me")
        assert info.value.retry_after == 600
        assert sleeps == []

    def test_max_retries_setting(
        self,
        client: GraphClient,
        graph: GraphMock,
        sleeps: list[float],
        settings: Settings,
    ) -> None:
        settings.SOURCES_ONEDRIVE_MAX_RETRIES = 1
        graph.inject(503, times=1)
        with pytest.raises(Throttled):
            client.get_json("/me")
        assert sleeps == []

    def test_network_errors_are_retried(
        self,
        ms_account: MemoryAccount,
        graph: GraphMock,
        sleeps: list[float],
    ) -> None:
        failures = {"left": 2}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "graph.microsoft.com" and failures["left"]:
                failures["left"] -= 1
                raise httpx.ConnectError("boom", request=request)
            return graph.handle(request)

        with GraphClient(
            ms_account,
            transport=httpx.MockTransport(handler),
            sleep=sleeps.append,
        ) as client:
            assert client.get_json("/me")["id"]
        assert sleeps == [1.0, 2.0]

    def test_network_down_raises_unavailable(
        self,
        ms_account: MemoryAccount,
        graph: GraphMock,
        sleeps: list[float],
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "graph.microsoft.com":
                raise httpx.ReadTimeout("slow", request=request)
            return graph.handle(request)

        with (
            GraphClient(
                ms_account,
                transport=httpx.MockTransport(handler),
                sleep=sleeps.append,
            ) as client,
            pytest.raises(SourceUnavailable),
        ):
            client.get_json("/me")
        assert len(sleeps) == 3


class TestErrors:
    def test_404(self, client: GraphClient) -> None:
        with pytest.raises(ItemNotFound):
            client.get_json("/me/drive/items/nope")

    def test_404_ok(self, client: GraphClient) -> None:
        response = client.request("GET", "/me/drive/items/nope", not_found_ok=True)
        assert response.status_code == 404

    def test_410(self, client: GraphClient, graph: GraphMock) -> None:
        graph.inject(410, code="resyncRequired")
        with pytest.raises(ResyncRequired):
            client.get_json("/me/drive/root/delta")

    def test_403(self, client: GraphClient, graph: GraphMock) -> None:
        graph.inject(403, code="accessDenied")
        with pytest.raises(GraphError) as info:
            client.get_json("/me")
        assert info.value.code == "accessDenied"
        assert isinstance(info.value, SourceUnavailable)

    def test_non_json_error(self, ms_account: MemoryAccount, graph: GraphMock) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "graph.microsoft.com":
                return httpx.Response(400, text="nope")
            return graph.handle(request)

        with (
            GraphClient(ms_account, transport=httpx.MockTransport(handler)) as client,
            pytest.raises(GraphError, match="400"),
        ):
            client.get_json("/me")


class TestPaging:
    def test_follows_next_link(
        self,
        client: GraphClient,
        graph_account: FakeAccount,
        graph: GraphMock,
    ) -> None:
        drive = graph_account.drive
        for i in range(7):
            drive.create(f"/f{i}.pdf", b"x")
        drive.page_size = 3
        entries = list(client.paginate("/me/drive/root/delta"))
        names = {e["name"] for e in entries}
        assert {f"f{i}.pdf" for i in range(7)} <= names
        delta_calls = [r for r in graph.requests if r.url.path.endswith("/delta")]
        assert len(delta_calls) == 3

    def test_limit(self, client: GraphClient, graph_account: FakeAccount) -> None:
        for i in range(5):
            graph_account.drive.create(f"/f{i}.pdf", b"x")
        graph_account.drive.page_size = 2
        assert len(list(client.paginate("/me/drive/root/delta", limit=3))) == 3


class TestLogging:
    def test_logs_contain_no_tokens_or_queries(
        self,
        client: GraphClient,
        graph: GraphMock,
        ms_account: MemoryAccount,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph.inject(503, times=1)
        with caplog.at_level(logging.DEBUG, logger="paperless.sources.onedrive"):
            client.get_json("/me", params={"token": "secret-token"})
        text = caplog.text
        assert "/v1.0/me" in text
        assert "secret-token" not in text
        assert ms_account.credentials["access_token"] not in text
        assert ms_account.credentials["refresh_token"] not in text


class TestRetryAfter:
    def test_seconds(self) -> None:
        assert parse_retry_after("12") == 12.0
        assert parse_retry_after("1.5") == 1.5

    def test_http_date(self) -> None:
        when = datetime.now(UTC) + timedelta(seconds=30)
        value = parse_retry_after(format_datetime(when, usegmt=True))
        assert value is not None
        assert 25 < value <= 31

    @pytest.mark.parametrize("value", [None, "", "soon"])
    def test_invalid(self, value: str | None) -> None:
        assert parse_retry_after(value) is None

    def test_negative(self) -> None:
        assert parse_retry_after("-5") == 0.0
