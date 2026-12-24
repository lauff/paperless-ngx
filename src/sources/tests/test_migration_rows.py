"""Rows from data migrations survive the fork's transactional tests."""

from __future__ import annotations

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command

from documents.models import Tag
from paperless.models import ApplicationConfiguration
from sources.testing.migration_rows import restore_after_teardown
from sources.testing.migration_rows import restore_rows

pytestmark = pytest.mark.django_db


def test_restore_recreates_the_configuration_singleton() -> None:
    ApplicationConfiguration.objects.all().delete()
    restore_rows()
    assert ApplicationConfiguration.objects.count() == 1


def test_restore_keeps_an_existing_singleton() -> None:
    # (an upstream transactional test on this worker may have flushed it)
    config = ApplicationConfiguration.objects.first() or (
        ApplicationConfiguration.objects.create()
    )
    restore_rows()
    assert list(ApplicationConfiguration.objects.all()) == [config]


@pytest.mark.django_db(transaction=True)
def test_teardown_hook_restores_after_a_transactional_test(
    request: pytest.FixtureRequest,
) -> None:
    # Self-contained (pytest-randomly shuffles the order, so a pair of tests
    # relying on running one after the other is flaky): simulate the flush and
    # drive the hook body for this transactional test item.
    call_command("flush", interactive=False, verbosity=0)
    Tag.objects.create(name="uses an ID").delete()
    hook = restore_after_teardown(request.node)
    next(hook)  # the flush would happen here
    with pytest.raises(StopIteration):
        next(hook)
    assert ApplicationConfiguration.objects.count() == 1
    assert ContentType.objects.filter(pk=1).exists()
    assert Tag.objects.create(name="first").pk == 1


def test_teardown_hook_ignores_non_transactional_tests(
    request: pytest.FixtureRequest,
) -> None:
    ApplicationConfiguration.objects.all().delete()
    hook = restore_after_teardown(request.node)
    next(hook)
    with pytest.raises(StopIteration):
        next(hook)
    assert ApplicationConfiguration.objects.count() == 0
