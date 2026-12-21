from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sources.testing import migration_rows
from sources.testing.row_locks import row_lock_guard  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    return (yield from migration_rows.restore_after_teardown(item))
