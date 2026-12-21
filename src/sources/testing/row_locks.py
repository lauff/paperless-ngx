"""Guard against row locks that PostgreSQL refuses or that lock too much.

``select_for_update()`` combined with ``select_related()`` locks the rows of
every joined table. PostgreSQL refuses that for the nullable side of an
outer join (``FOR UPDATE cannot be applied to the nullable side of an outer
join``) and otherwise locks rows nobody meant to lock (with ``skip_locked``
that even hides unrelated rows). SQLite ignores ``FOR UPDATE`` completely,
so the test suite cannot see either problem (#153).

:func:`guard` records every fork query that locks rows while joining other
tables without ``of=...``; the fork conftests fail the test if it finds one.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.db.models.query import QuerySet

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Apps whose queries are checked (upstream code is not ours to change).
FORK_APPS = ("sources", "sources_local", "sources_onedrive", "sources_windows_agent")


def violation(qs: QuerySet) -> str | None:
    """Why ``qs`` locks joined rows, or ``None`` if it is fine."""
    query = qs.query
    if not query.select_for_update or query.select_for_update_of:
        return None
    if qs.model._meta.app_label not in FORK_APPS:
        return None
    if not query.select_related:
        return None
    return (
        f"{qs.model.__name__}: select_for_update() with select_related() "
        "locks the joined rows too and fails on PostgreSQL for nullable "
        'relations; pass of=("self",)'
    )


@contextmanager
def guard() -> Iterator[list[str]]:
    """Collect :func:`violation` messages of all queries run inside."""
    found: list[str] = []
    original = QuerySet._fetch_all

    def checked(qs: QuerySet) -> None:
        problem = violation(qs)
        if problem is not None and problem not in found:
            found.append(problem)
        return original(qs)

    with mock.patch.object(QuerySet, "_fetch_all", checked):
        yield found


@pytest.fixture(autouse=True)
def row_lock_guard() -> Iterator[None]:
    """Autouse in the fork conftests: fail tests that lock joined rows."""
    with guard() as found:
        yield
    if found:
        pytest.fail("\n".join(found), pytrace=False)
