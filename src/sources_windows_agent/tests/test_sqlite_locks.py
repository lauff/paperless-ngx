"""Test helper: wait for shared-cache table locks of the SQLite test DB."""

from __future__ import annotations

import sqlite3
import threading

import pytest
from django.db import OperationalError
from django.db import connection
from django.db import connections
from django.db import transaction

from sources.models import SourceDrive
from sources.testing.factories import SourceDriveFactory
from sources_windows_agent.testing.sqlite_locks import is_table_lock
from sources_windows_agent.testing.sqlite_locks import wait_for_table_locks

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "sqlite",
        reason="only the SQLite test database has shared-cache table locks",
    ),
]


def hold_write_lock(drive_pk: int, locked: threading.Event, release: threading.Event):
    """Another connection writes the table and keeps its transaction open."""

    def run() -> None:
        try:
            with transaction.atomic():
                SourceDrive.objects.filter(pk=drive_pk).update(name="writer")
                locked.set()
                release.wait(5)
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()
    assert locked.wait(5)
    return thread


def in_memory_shared_cache() -> bool:
    return "mode=memory" in str(connection.settings_dict.get("NAME", "")) or (
        connection.is_in_memory_db()
    )


@pytest.fixture
def drive_pk() -> int:
    if not in_memory_shared_cache():
        pytest.skip("file databases wait with the busy timeout")
    return SourceDriveFactory().pk


def test_without_helper_a_reader_fails_at_once(drive_pk: int) -> None:
    locked, release = threading.Event(), threading.Event()
    thread = hold_write_lock(drive_pk, locked, release)
    try:
        with pytest.raises(OperationalError, match="table is locked"):
            list(SourceDrive.objects.filter(pk=drive_pk))
    finally:
        release.set()
        thread.join()


def test_helper_waits_until_the_writer_commits(drive_pk: int) -> None:
    locked, release = threading.Event(), threading.Event()
    thread = hold_write_lock(drive_pk, locked, release)
    threading.Timer(0.2, release.set).start()
    try:
        with wait_for_table_locks():
            (drive,) = SourceDrive.objects.filter(pk=drive_pk)
    finally:
        release.set()
        thread.join()
    assert drive.name == "writer"


def test_helper_gives_up_after_the_wait(drive_pk: int) -> None:
    locked, release = threading.Event(), threading.Event()
    thread = hold_write_lock(drive_pk, locked, release)
    try:
        with (
            wait_for_table_locks(wait=0.1),
            pytest.raises(OperationalError, match="table is locked"),
        ):
            list(SourceDrive.objects.filter(pk=drive_pk))
    finally:
        release.set()
        thread.join()


def test_helper_restores_the_cursor() -> None:
    from django.db.backends.sqlite3 import base

    before = base.SQLiteCursorWrapper.execute
    with wait_for_table_locks():
        assert base.SQLiteCursorWrapper.execute is not before
    assert base.SQLiteCursorWrapper.execute is before


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (sqlite3.OperationalError("database table is locked: x"), True),
        (sqlite3.OperationalError("database is locked"), False),
        (sqlite3.OperationalError("no such table: x"), False),
        (ValueError("database table is locked"), False),
    ],
)
def test_is_table_lock(exc: BaseException, expected: bool) -> None:  # noqa: FBT001
    assert is_table_lock(exc) is expected
