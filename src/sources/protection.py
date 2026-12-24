"""Safety net: upstream code never writes below a source folder (#52).

Originals of indexed documents are only changed by the queue of file operations
(:mod:`sources.fileops`) through the adapters. #49-#51 make sure no upstream
code path is asked to change them. This module is the last line of defence
in case an upstream update adds a new write path: the upstream helpers that
move files and remove directories call :func:`ensure_not_in_source` before
touching anything, and the system check :func:`source_roots_check` refuses
configurations where a source folder overlaps paperless' own directories.

Only adapters whose files are on this machine have a folder to protect; they
expose it as the classmethod ``protected_root(drive)``.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger("paperless.sources.protection")

#: Seconds the list of protected folders is reused before it is read again.
ROOTS_TTL_SECONDS = 30.0

_cache: tuple[float, tuple[Path, ...]] | None = None
_lock = threading.Lock()


class ProtectedSourcePathError(PermissionError):
    """An operation would write below a source folder."""


def _load_roots() -> tuple[Path, ...]:
    from sources.models import SourceDrive
    from sources.registry import registry

    roots: list[Path] = []
    for drive in SourceDrive.objects.select_related("account"):
        try:
            adapter_cls = registry.get(drive.account.adapter_type)
        except Exception:  # unknown adapter: nothing on this machine to protect
            continue
        protected_root = getattr(adapter_cls, "protected_root", None)
        if protected_root is None:
            continue
        roots.append(Path(protected_root(drive)).resolve())
    return tuple(roots)


def source_roots(*, refresh: bool = False) -> tuple[Path, ...]:
    """Resolved folders of all local drives (active or not), cached briefly.

    If the database can't be read (e.g. while it is being migrated), nothing
    is protected by this check; the system check and the read-only mount
    still are.
    """
    global _cache
    with _lock:
        if (
            not refresh
            and _cache is not None
            and time.monotonic() - _cache[0] < ROOTS_TTL_SECONDS
        ):
            return _cache[1]
    try:
        roots = _load_roots()
    except Exception as exc:
        logger.debug("Cannot read source folders: %s", exc)
        return ()
    with _lock:
        _cache = (time.monotonic(), roots)
    return roots


def invalidate_roots(**kwargs: Any) -> None:
    """Forget the cached folders (connected to drive changes)."""
    global _cache
    with _lock:
        _cache = None


def protected_root_of(path: Path | str) -> Path | None:
    """The source folder that contains ``path`` (or is it), else ``None``."""
    resolved = Path(path).resolve()
    for root in source_roots():
        if resolved == root or root in resolved.parents:
            return root
    return None


def ensure_not_in_source(*paths: Path | str | None, action: str = "write") -> None:
    """Raise :class:`ProtectedSourcePathError` if any path is in a source folder.

    ``None`` entries are ignored, so callers can pass optional paths.
    """
    for path in paths:
        if path is None:
            continue
        root = protected_root_of(path)
        if root is not None:
            logger.error(
                "Refusing to %s %s: it is inside the source folder %s, "
                "which only the queue of file operations may change.",
                action,
                path,
                root,
            )
            msg = f"Refusing to {action} {path}: inside source folder {root}"
            raise ProtectedSourcePathError(msg)


def overlapping_settings(
    root: Path,
    names: Iterable[str],
) -> list[tuple[str, Path]]:
    """Settings (by name) whose directory overlaps ``root``."""
    from django.conf import settings

    resolved = root.resolve()
    found = []
    for name in names:
        value = getattr(settings, name, None)
        if not value:
            continue
        other = Path(value).resolve()
        if other == resolved or other in resolved.parents or resolved in other.parents:
            found.append((name, other))
    return found


#: Directories paperless writes to; none may overlap a source folder.
PAPERLESS_DIRS = (
    "DATA_DIR",
    "MEDIA_ROOT",
    "ORIGINALS_DIR",
    "ARCHIVE_DIR",
    "THUMBNAIL_DIR",
    "CONSUMPTION_DIR",
    "SCRATCH_DIR",
    "EMPTY_TRASH_DIR",
    "SOURCES_TMP_DIR",
)
