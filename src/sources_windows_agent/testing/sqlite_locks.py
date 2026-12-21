"""Let concurrent test threads wait for SQLite table locks.

Tests that run the agent's WebSocket consumer next to the test thread (the
end-to-end test) use Django's in-memory SQLite test database, which shares
one cache between connections. In shared-cache mode SQLite does not wait for
a table that another connection is writing: the statement fails at once with
"database table is locked" (``SQLITE_LOCKED``; the busy timeout does not
apply). In the test that ends the agent connection at random points, e.g. when
a heartbeat updates the device while the test thread consumes a document.

:func:`wait_for_table_locks` retries such statements for a few seconds, like
the busy timeout does for file databases and like PostgreSQL waits for row
locks in production. Only for tests; production code is unchanged.
"""

from __future__ import annotations

import contextlib
import sqlite3
import time
from typing import TYPE_CHECKING
from typing import Any

from django.db.backends.sqlite3 import base

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

#: Longest time a statement waits for a table lock (seconds).
LOCK_WAIT = 10.0
#: Pause between attempts (seconds).
RETRY_DELAY = 0.01


def is_table_lock(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and (
        "database table is locked" in str(exc)
        or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_LOCKED_SHAREDCACHE
    )


def _retrying(method: Callable[..., Any], wait: float) -> Callable[..., Any]:
    def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        deadline = time.monotonic() + wait
        while True:
            try:
                return method(self, *args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not is_table_lock(exc) or time.monotonic() >= deadline:
                    raise
            time.sleep(RETRY_DELAY)

    return call


@contextlib.contextmanager
def wait_for_table_locks(wait: float = LOCK_WAIT) -> Iterator[None]:
    """Retry statements that fail with a shared-cache table lock."""
    cursor = base.SQLiteCursorWrapper
    originals = {name: cursor.__dict__[name] for name in ("execute", "executemany")}
    for name, method in originals.items():
        setattr(cursor, name, _retrying(method, wait))
    try:
        yield
    finally:
        for name, method in originals.items():
            setattr(cursor, name, method)
