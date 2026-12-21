"""Push notifications trigger syncs (#87)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest

from sources_windows_agent import notifications
from sources_windows_agent import protocol
from sources_windows_agent import services
from sources_windows_agent.testing import harness
from sources_windows_agent.tests.test_services import SHARES

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from sources_windows_agent.models import AgentDevice
    from sources_windows_agent.testing.sim_agent import SimShare

pytestmark = pytest.mark.django_db


@pytest.fixture
def drive(device: AgentDevice, settings: Settings):
    settings.SOURCES_ENABLED = True
    services.update_shares(device, SHARES)
    with mock.patch("sources.services.queue_sync"):
        return services.enable_share(device.shares.get(share_id="s-1"))


@pytest.fixture
def apply_async():
    with mock.patch("sources.tasks.sync_drive.apply_async") as patched:
        yield patched


def test_changes_available_queues_a_sync(device, drive, apply_async) -> None:
    assert notifications.changes_available(device.pk, "s-1")
    apply_async.assert_called_once()
    assert apply_async.call_args.kwargs["args"] == [drive.pk]
    assert apply_async.call_args.kwargs["countdown"] == notifications.DEBOUNCE_SECONDS


def test_burst_is_debounced(device, drive, apply_async) -> None:
    queued = sum(notifications.changes_available(device.pk, "s-1") for _ in range(1000))
    assert queued == 1
    assert apply_async.call_count == 1


@pytest.mark.parametrize("share_id", ["s-2", "unknown"])
def test_only_enabled_shares(device, drive, apply_async, share_id: str) -> None:
    assert not notifications.changes_available(device.pk, share_id)
    apply_async.assert_not_called()


def test_disabled_share(device, drive, apply_async) -> None:
    services.disable_share(device.shares.get(share_id="s-1"))
    assert not notifications.changes_available(device.pk, "s-1")


def test_sources_disabled(device, drive, apply_async, settings: Settings) -> None:
    settings.SOURCES_ENABLED = False
    assert not notifications.changes_available(device.pk, "s-1")
    apply_async.assert_not_called()


def test_other_device_cannot_trigger(device, drive, apply_async) -> None:
    assert not notifications.changes_available(device.pk + 1, "s-1")


def test_connected_syncs_enabled_shares_once(device, drive, apply_async) -> None:
    assert notifications.connected(device) == 1
    assert apply_async.call_args.kwargs["args"] == [drive.pk]


@pytest.mark.usefixtures("agent_settings")
def test_notification_over_the_wire(
    connect,
    pairing: services.PairResult,
    sim_share: SimShare,
    enabled,
    agent_settings: Settings,
) -> None:
    agent_settings.SOURCES_ENABLED = True
    with mock.patch("sources.tasks.sync_drive.apply_async") as patched:
        agent = connect([sim_share])
        # one sync after connecting, one for the notification after the window
        harness.run(_wait(lambda: patched.call_count == 1))
        from django.core.cache import cache

        cache.clear()
        harness.run(agent.changes_available("s-docs"))
        harness.run(_wait(lambda: patched.call_count == 2))
    assert all(c.kwargs["args"] == [enabled.pk] for c in patched.call_args_list)
    assert protocol.CHANGES_AVAILABLE == "changes_available"


async def _wait(predicate, timeout: float = 5) -> None:
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            msg = "condition not met"
            raise AssertionError(msg)
        await asyncio.sleep(0.02)
