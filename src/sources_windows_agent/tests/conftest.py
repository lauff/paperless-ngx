from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.core.cache import cache

from sources_windows_agent import services

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from sources_windows_agent.models import AgentDevice


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()


@pytest.fixture
def paired(admin_user: User) -> services.PairResult:
    """A paired device (token in ``.token``)."""
    code = services.create_pairing_code(admin_user)
    return services.pair(
        code=code.code,
        device_id="d-test-1",
        device_name="MARKUS-PC",
        agent_version="1.0.0",
        ip="10.0.0.1",
    )


@pytest.fixture
def device(paired: services.PairResult) -> AgentDevice:
    return paired.device
