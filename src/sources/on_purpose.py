"""Whether a document is deleted on purpose, i.e. together with its file (#194).

Documents also go to the trash because of path rules, because their file is gone
or because their source is removed. Those never lose a file, so deleting files
has to be asked for: the upstream functions with which users delete documents
carry :func:`deletes_files`. Without any imports, because they load early.
"""

from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING
from typing import ParamSpec
from typing import TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

P = ParamSpec("P")
R = TypeVar("R")

_on_purpose: ContextVar[bool | None] = ContextVar("sources_deletes_files", default=None)


def deletes_files(function: Callable[P, R]) -> Callable[P, R]:
    """For upstream functions with which a user deletes documents.

    Everything else that moves documents to the trash leaves the files alone.
    """

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        if _on_purpose.get() is not None:
            return function(*args, **kwargs)
        token = _on_purpose.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            _on_purpose.reset(token)

    return wrapper


@contextmanager
def keeps_files() -> Iterator[None]:
    """Paperless itself deletes documents, whose files have to stay."""
    token = _on_purpose.set(False)
    try:
        yield
    finally:
        _on_purpose.reset(token)


def on_purpose() -> bool:
    return bool(_on_purpose.get())
