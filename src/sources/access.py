"""Central access to originals.

Every place in paperless that reads an original should go through this
module (switching upstream callers over happens in #37):

* :func:`original_file` - context manager yielding a local path.
* :func:`open_original` - binary stream, for downloads without a temp file.
* :func:`is_external` - whether a document lives in a source.

For upstream documents the behavior is identical to ``document.source_path``
/ ``document.source_file``. For external documents the original is read from
the preferred present location through its adapter, falling back to the next
location if one is unreachable. Temporary copies are removed after use, also
on exceptions; the original itself is never touched.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import time
from contextlib import ExitStack
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from typing import BinaryIO

from sources import conf
from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceError
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UnknownAdapter
from sources.locations import has_locations
from sources.locations import present_locations

if TYPE_CHECKING:
    from collections.abc import Iterator

    from documents.models import Document
    from sources.models import DocumentLocation

logger = logging.getLogger("paperless.sources.access")

#: Errors after which the next location is tried.
FALLBACK_ERRORS: tuple[type[Exception], ...] = (
    SourceUnavailable,
    ItemNotFound,
    AuthExpired,
    Throttled,
    UnknownAdapter,
    OSError,
)


class OriginalUnavailable(SourceError):
    """No location of an external document could be read."""

    def __init__(self, document: Document, errors: list[tuple[str, Exception]]) -> None:
        self.document = document
        self.errors = errors
        details = (
            "; ".join(f"{where}: {exc}" for where, exc in errors)
            or "no present location"
        )
        super().__init__(
            f"Original of document {document.pk} is unavailable ({details})",
        )


def is_external(document: Document) -> bool:
    """Whether the document's original lives in a source (not in MEDIA_ROOT)."""
    if document.pk is None:
        return False
    return has_locations(document)


# --------------------------------------------------------------------------
# Local path
# --------------------------------------------------------------------------


@contextmanager
def original_file(document: Document) -> Iterator[Path]:
    """Yield a local, read-only path to the original of ``document``.

    Upstream documents: ``document.source_path`` itself, nothing is copied.
    External documents: the adapter's ``fetch`` of the preferred present
    location (or the fetched-originals cache, if enabled). Raises
    :class:`OriginalUnavailable` if no location can be read.
    """
    if not is_external(document):
        yield Path(document.source_path)
        return

    errors: list[tuple[str, Exception]] = []
    with ExitStack() as stack:
        path: Path | None = None
        for location in present_locations(document):
            try:
                path = stack.enter_context(_fetch_location(location))
            except FALLBACK_ERRORS as exc:
                logger.warning(
                    "Cannot read %s, trying next location: %s",
                    location,
                    exc,
                )
                errors.append((str(location), exc))
                continue
            break
        if path is None:
            raise OriginalUnavailable(document, errors)
        # Exceptions raised by the caller's block are not caught above, so
        # they never cause a fallback, and ExitStack cleans up the copy.
        yield path


@contextmanager
def _fetch_location(location: DocumentLocation) -> Iterator[Path]:
    adapter = location.drive.get_adapter()
    item = location.as_item()
    if conf.cache_max_bytes() > 0:
        cached = _cache.get(location)
        if cached is not None:
            yield cached
            return
        with adapter.fetch(item) as fetched:
            yield _cache.put(location, Path(fetched))
        return
    with adapter.fetch(item) as fetched:
        yield Path(fetched)


# --------------------------------------------------------------------------
# Stream
# --------------------------------------------------------------------------


def open_original(document: Document) -> BinaryIO:
    """Open the original of ``document`` as a binary stream (caller closes it)."""
    if not is_external(document):
        return Path(document.source_path).open("rb")
    errors: list[tuple[str, Exception]] = []
    for location in present_locations(document):
        try:
            adapter = location.drive.get_adapter()
            return adapter.open_stream(location.as_item())
        except FALLBACK_ERRORS as exc:
            logger.warning("Cannot stream %s, trying next location: %s", location, exc)
            errors.append((str(location), exc))
    raise OriginalUnavailable(document, errors)


# --------------------------------------------------------------------------
# Optional cache of fetched originals
# --------------------------------------------------------------------------


class FetchCache:
    """Small LRU-by-mtime cache of fetched originals below ``<tmp>/cache``.

    Off unless ``PAPERLESS_SOURCES_CACHE_MAX_MB`` > 0. Entries are keyed by
    location and content version (ETag/cTag/hash), so a modified file is
    never served from the cache. Entries expire after
    ``PAPERLESS_SOURCES_CACHE_TTL_SECONDS``.
    """

    def directory(self) -> Path:
        return conf.tmp_dir() / "cache"

    def _key(self, location: DocumentLocation) -> str:
        version = "|".join(
            [
                str(location.drive_id),
                location.external_id,
                location.etag,
                location.ctag,
                location.sha256,
                location.source_hash,
                str(location.size),
            ],
        )
        return hashlib.sha256(version.encode()).hexdigest()

    def _entry(self, location: DocumentLocation) -> Path:
        return (
            self.directory() / self._key(location) / (location.file_name or "original")
        )

    def get(self, location: DocumentLocation) -> Path | None:
        entry = self._entry(location)
        try:
            age = time.time() - entry.stat().st_mtime
        except FileNotFoundError:
            return None
        if age > conf.cache_ttl_seconds():
            shutil.rmtree(entry.parent, ignore_errors=True)
            return None
        return entry

    def put(self, location: DocumentLocation, fetched: Path) -> Path:
        entry = self._entry(location)
        entry.parent.mkdir(parents=True, exist_ok=True)
        tmp = entry.with_name(entry.name + f".{os.getpid()}.part")
        shutil.copyfile(fetched, tmp)
        tmp.replace(entry)
        self.evict()
        if not entry.exists():  # larger than the whole cache
            return fetched
        return entry

    def evict(self) -> None:
        """Remove expired entries, then the oldest until under the size limit."""
        root = self.directory()
        if not root.is_dir():
            return
        limit = conf.cache_max_bytes()
        ttl = conf.cache_ttl_seconds()
        now = time.time()
        entries: list[tuple[float, int, Path]] = []
        for folder in root.iterdir():
            files = (
                [f for f in folder.iterdir() if f.is_file()] if folder.is_dir() else []
            )
            if not files:
                shutil.rmtree(folder, ignore_errors=True)
                continue
            mtime = max(f.stat().st_mtime for f in files)
            size = sum(f.stat().st_size for f in files)
            if now - mtime > ttl:
                shutil.rmtree(folder, ignore_errors=True)
                continue
            entries.append((mtime, size, folder))
        total = sum(size for _, size, _ in entries)
        for _, size, folder in sorted(entries):
            if total <= limit:
                break
            shutil.rmtree(folder, ignore_errors=True)
            total -= size

    def clear(self) -> None:
        shutil.rmtree(self.directory(), ignore_errors=True)


_cache = FetchCache()


# --------------------------------------------------------------------------
# Temp directory housekeeping
# --------------------------------------------------------------------------


#: Subdirectory with copies queued for index-only consumption (see
#: ``sources.indexer``). They wait for a consume task, possibly for days during
#: a large initial sync, so they get a much longer grace period.
BORROWED_DIR = "borrowed"
BORROWED_MAX_AGE_SECONDS = 14 * 24 * 3600


def _cleanup_borrowed(folder: Path, now: float, max_age_seconds: float) -> int:
    removed = 0
    for entry in folder.iterdir():
        try:
            # st_ctime: when the copy was made (its mtime is the source file's).
            if entry.is_symlink() or now - entry.lstat().st_ctime >= max_age_seconds:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                removed += 1
        except OSError as exc:  # pragma: no cover - best effort
            logger.debug("Could not remove %s: %s", entry, exc)
    return removed


def cleanup_tmp_dir(
    max_age_seconds: float = 6 * 3600,
    borrowed_max_age_seconds: float = BORROWED_MAX_AGE_SECONDS,
) -> int:
    """Remove leftovers in ``PAPERLESS_SOURCES_TMP_DIR`` older than ``max_age_seconds``.

    Called on startup. Only entries older than the threshold are removed, so
    a copy that another process is using right now survives. Copies queued
    for consumption (``borrowed/``) are kept for ``borrowed_max_age_seconds``.
    Returns the number of removed entries. Never touches anything outside the
    temp dir.
    """
    root = conf.tmp_dir()
    if not root.is_dir():
        return 0
    removed = 0
    now = time.time()
    for entry in root.iterdir():
        try:
            if entry.name == BORROWED_DIR and entry.is_dir() and not entry.is_symlink():
                removed += _cleanup_borrowed(entry, now, borrowed_max_age_seconds)
                continue
            if entry.is_symlink():
                entry.unlink()
                removed += 1
                continue
            if now - entry.stat().st_mtime < max_age_seconds:
                continue
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError as exc:  # pragma: no cover - best effort
            logger.debug("Could not remove %s: %s", entry, exc)
    return removed
