"""Fixtures for tests that connect simulated agents."""

from __future__ import annotations

from pathlib import Path  # noqa: TC003 - fixture annotations
from typing import TYPE_CHECKING

import pytest

from paperless_testing.factories import UserFactory
from sources_windows_agent import services
from sources_windows_agent.testing import harness
from sources_windows_agent.testing.sim_agent import SimAgent
from sources_windows_agent.testing.sim_agent import SimShare

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings


@pytest.fixture
def agent_settings(settings: Settings, tmp_path: Path) -> Settings:
    settings.SOURCES_AGENT_ALLOW_INSECURE = False
    settings.SOURCES_AGENT_REQUEST_TIMEOUT = 5
    settings.SOURCES_AGENT_STREAM_TIMEOUT = 5
    settings.SOURCES_ENABLED = False
    settings.DATA_DIR = tmp_path / "data"
    settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"
    return settings


@pytest.fixture
def pairing(transactional_db: None, agent_settings: Settings) -> services.PairResult:
    admin = UserFactory.create(is_staff=True, is_superuser=True)
    code = services.create_pairing_code(admin)
    return services.pair(code=code.code, device_id="d-sim", device_name="SIM-PC")


@pytest.fixture
def share_root(tmp_path: Path) -> Path:
    root = tmp_path / "share"
    root.mkdir()
    return root


@pytest.fixture
def sim_share(share_root: Path) -> SimShare:
    return SimShare(
        share_id="s-docs",
        root=share_root,
        name="Documents",
        native_root="D:\\Documents",
        mode="upload_only",
    )


@pytest.fixture
def old_agent(sim_share: SimShare) -> SimShare:
    """``sim_share`` of an agent that knows no modes (before #192)."""
    sim_share.mode = None
    sim_share.uploads_allowed = True
    return sim_share


@pytest.fixture
def connect(pairing: services.PairResult) -> Iterator:
    """``connect(shares, **kwargs)`` → connected :class:`SimAgent`; all are
    stopped at the end of the test."""
    agents: list[SimAgent] = []

    def _connect(
        shares: list[SimShare],
        token: str | None = None,
        **kwargs,
    ) -> SimAgent:
        agent = harness.connect(token or pairing.token, shares, **kwargs)
        agents.append(agent)
        return agent

    yield _connect
    for agent in agents:
        harness.run(agent.stop())
    harness.close_db_connections()


@pytest.fixture
def enabled(pairing: services.PairResult, sim_share: SimShare):
    """Enable ``sim_share`` on the server (before the agent connects)."""
    services.update_shares(pairing.device, [sim_share.describe()])
    share = pairing.device.shares.get(share_id=sim_share.share_id)
    return services.enable_share(share, rules=[])
