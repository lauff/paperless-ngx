from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sources.registry import registry
from sources.testing import migration_rows
from sources.testing.cloud import BACKENDS
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.cloud import isolate_queue
from sources.testing.row_locks import row_lock_guard  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from pathlib import Path
    from typing import Any

    from pytest_django.fixtures import SettingsWrapper


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    return (yield from migration_rows.restore_after_teardown(item))


@pytest.fixture
def cloud_adapter() -> Iterator[type[CloudAdapter]]:
    registry.register(CloudAdapter)
    BACKENDS.clear()
    CloudAdapter.hook = None
    CloudAdapter.allow_upload = True
    CloudAdapter.direct = False
    yield CloudAdapter
    registry.unregister(CloudAdapter.type_key)
    BACKENDS.clear()


@pytest.fixture
def cloud(
    db: None,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cloud_adapter: type[CloudAdapter],
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> Cloud:
    """A source with files that can be moved; the test runs its queue."""
    isolate_queue(settings, monkeypatch, tmp_path / "state")
    return Cloud(django_capture_on_commit_callbacks)
