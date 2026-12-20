"""Shared Graph fixtures. Documented in README.md in this folder."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sources_onedrive.tests.graph_mock import FakeAccount
from sources_onedrive.tests.graph_mock import GraphMock

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx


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
