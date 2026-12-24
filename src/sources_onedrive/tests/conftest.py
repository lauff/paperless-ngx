"""Shared Graph fixtures. Documented in README.md in this folder."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sources.testing.row_locks import row_lock_guard  # noqa: F401
from sources_onedrive.tests.fakes import MemoryAccount
from sources_onedrive.tests.graph_mock import FakeAccount
from sources_onedrive.tests.graph_mock import GraphMock

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    import httpx
    from pytest_django.fixtures import Settings


@pytest.fixture(autouse=True)
def _onedrive_settings(settings: Settings, tmp_path: Path) -> None:
    """App registration matching the fake, isolated data/temp folders and
    a retry budget that keeps tests fast."""
    settings.SOURCES_ONEDRIVE_CLIENT_ID = "test-client-id"
    settings.SOURCES_ONEDRIVE_CLIENT_SECRET = "test-client-secret"
    settings.SOURCES_ONEDRIVE_TENANT = "common"
    settings.SOURCES_ONEDRIVE_MAX_RETRIES = 4
    settings.SOURCES_ONEDRIVE_MAX_RETRY_WAIT = 120
    settings.DATA_DIR = tmp_path / "data"
    settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"


@pytest.fixture
def sleeps() -> list[float]:
    """Collects the waits of a ``GraphClient`` instead of sleeping."""
    return []


def memory_account(fake: FakeAccount, *, write: bool = False) -> MemoryAccount:
    """Credentials as stored after a sign-in of ``fake`` (refresh token only)."""
    return MemoryAccount(
        {
            "refresh_token": fake.refresh_token,
            "token_tenant": "common",
            "scope": "Files.ReadWrite.All" if write else "Files.Read.All",
        },
    )


@pytest.fixture
def ms_account(graph_account: FakeAccount) -> MemoryAccount:
    """Stored credentials of ``graph_account``."""
    return memory_account(graph_account)


@pytest.fixture
def ms_business_account(graph_business_account: FakeAccount) -> MemoryAccount:
    """Stored credentials of ``graph_business_account``."""
    return memory_account(graph_business_account)


@pytest.fixture
def graph() -> GraphMock:
    """Empty Graph fake (no accounts)."""
    return GraphMock()


@pytest.fixture
def graph_account(graph: GraphMock) -> FakeAccount:
    """A personal Microsoft account with an empty OneDrive."""
    return graph.add_account("Markus Test", upn="test@outlook.com", kind="personal")


@pytest.fixture
def graph_business_account(graph: GraphMock) -> FakeAccount:
    """A work account with OneDrive for Business and a SharePoint site."""
    account = graph.add_account("Work User", upn="user@contoso.com", kind="business")
    graph.add_site("HR", libraries=("Documents", "Policies"))
    return account


@pytest.fixture
def graph_client(
    graph: GraphMock,
    graph_account: FakeAccount,
) -> Iterator[httpx.Client]:
    """httpx client authenticated as ``graph_account``, routed to the fake."""
    token = graph.issue_access_token(graph_account)
    with graph.client(
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=True,
    ) as client:
        yield client


@pytest.fixture
def graph_httpx(graph: GraphMock, httpx_mock) -> GraphMock:
    """Route all httpx traffic (pytest-httpx) to the fake, for code that
    creates its own clients."""
    graph.install(httpx_mock)
    return graph
