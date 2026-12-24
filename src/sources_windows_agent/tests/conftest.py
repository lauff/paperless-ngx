from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.core.cache import cache

from sources.testing import migration_rows
from sources.testing.row_locks import row_lock_guard  # noqa: F401
from sources_windows_agent import services
from sources_windows_agent.testing import harness
from sources_windows_agent.tests.agent_fixtures import agent_settings  # noqa: F401
from sources_windows_agent.tests.agent_fixtures import connect  # noqa: F401
from sources_windows_agent.tests.agent_fixtures import enabled  # noqa: F401
from sources_windows_agent.tests.agent_fixtures import old_agent  # noqa: F401
from sources_windows_agent.tests.agent_fixtures import pairing  # noqa: F401
from sources_windows_agent.tests.agent_fixtures import share_root  # noqa: F401
from sources_windows_agent.tests.agent_fixtures import sim_share  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User

    from sources_windows_agent.models import AgentDevice


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()


@pytest.fixture(autouse=True)
def _close_consumer_connections() -> Iterator[None]:
    """Tests that open the endpoint without the ``connect`` fixture (failed
    logins …) also leave a connection in asgiref's shared thread."""
    yield
    harness.close_db_connections()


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


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    return (yield from migration_rows.restore_after_teardown(item))
