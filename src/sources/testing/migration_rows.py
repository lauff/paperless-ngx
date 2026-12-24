"""Restore rows that migrations create, after a transactional test.

Transactional tests (``transactional_db``, ``django_db(transaction=True)``)
end with a flush of every table. That also deletes rows that data
migrations created once for the whole test database, e.g. the
``ApplicationConfiguration`` singleton. Upstream tests that run later on the
same worker and read that row (``ApplicationConfiguration.objects.first()``)
then fail at random, depending on the test order.

:func:`restore_after_teardown` is used by a ``pytest_runtest_teardown``
hook wrapper in the fork's test folders that have transactional tests (a
fixture would run before the flush).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest


def is_transactional(item: pytest.Item) -> bool:
    if "transactional_db" in getattr(item, "fixturenames", ()):
        return True
    marker = item.get_closest_marker("django_db")
    return bool(marker and marker.kwargs.get("transaction"))


def restore_rows() -> None:
    """Create what the data migrations create, if it is missing."""
    from paperless.models import ApplicationConfiguration

    if not ApplicationConfiguration.objects.exists():
        ApplicationConfiguration.objects.create()


def restart_sequences() -> None:
    """Flush again, so that all IDs start at 1. Only for an empty database."""
    from django.contrib.contenttypes.models import ContentType
    from django.core.management import call_command

    call_command("flush", interactive=False, reset_sequences=True, verbosity=0)
    ContentType.objects.clear_cache()


def restore_after_teardown(item: pytest.Item) -> Iterator[None]:
    """Body of a ``pytest_runtest_teardown`` hook wrapper: runs after every
    fixture of ``item`` was torn down, i.e. after the flush."""
    yield
    if not is_transactional(item):
        return
    from pytest_django.plugin import blocking_manager_key

    with item.config.stash[blocking_manager_key].unblock():
        restart_sequences()
        restore_rows()
