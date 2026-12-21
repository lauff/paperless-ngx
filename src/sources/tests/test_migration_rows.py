"""Rows from data migrations survive the fork's transactional tests."""

from __future__ import annotations

import pytest

from paperless.models import ApplicationConfiguration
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


class TestAfterFlush:
    @pytest.mark.django_db(transaction=True)
    def test_first_transactional(self) -> None:
        pass

    @pytest.mark.django_db(transaction=True)
    def test_then_singleton_is_back(self) -> None:
        # the flush after the previous transactional test removed the row;
        # the teardown hook in conftest.py recreated it
        assert ApplicationConfiguration.objects.count() == 1
