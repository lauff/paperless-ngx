from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from documents.tasks import consume_file
from sources import conf
from sources import fileops
from sources import tasks
from sources.registry import registry
from sources.testing import migration_rows
from sources.testing.cloud import BACKENDS
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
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
    settings.SOURCES_ENABLED = True
    settings.SOURCES_UPLOAD_DEFAULT_PATH = ""
    # Locks of its own: tests run in parallel, and all have a source with ID 1.
    monkeypatch.setattr(conf, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(fileops, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(fileops, "request_dispatch", lambda: None)
    monkeypatch.setattr(tasks.run_file_operations, "apply_async", lambda **kwargs: None)
    monkeypatch.setattr(consume_file, "apply_async", lambda **kwargs: None)
    monkeypatch.setattr(tasks.update_index, "delay", lambda *args: None)
    monkeypatch.setattr(tasks.trash_document, "delay", lambda *args: None)
    monkeypatch.setattr(tasks.sync_drive, "delay", lambda *args: None)
    return Cloud(django_capture_on_commit_callbacks)
