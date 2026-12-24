"""Central access to originals.

Every place in paperless that reads an original goes through this module
(upstream call sites are marked with ``# FORK(sources)``):

* :func:`original_file` - context manager yielding a local path.
* :func:`local_original` - local path for upstream call sites that cannot be
  wrapped in a ``with`` block (a *lease*, released at the end of the task or
  request).
* :func:`open_original` - binary stream, for downloads without a temp file.
* :func:`original_size` - size of the original without fetching it.
* :func:`is_external` - whether a document lives in a source.

For upstream documents the behavior is identical to ``document.source_path``
/ ``document.source_file``. For external documents the original is read from
its file in the source through the adapter. Temporary copies are removed after use, also
on exceptions; the original itself is never touched.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import math
import os
import shutil
import threading
import time
import uuid
from contextlib import ExitStack
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from typing import BinaryIO
from typing import ParamSpec
from typing import TypeVar

from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import APIException
from rest_framework.exceptions import ErrorDetail

from sources import conf
from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceError
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UnknownAdapter
from sources.locations import has_locations
from sources.locations import present_locations
from sources.versions import newest_version

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Iterator

    from documents.models import Document
    from sources.models import DocumentLocation

logger = logging.getLogger("paperless.sources.access")

P = ParamSpec("P")
R = TypeVar("R")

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
    """No location of an external document could be read.

    Raised as one of the two subclasses, chosen by :func:`unavailable`:
    :class:`OriginalMissing` (the file is gone) or
    :class:`SourceTemporarilyUnavailable` (try again later).
    """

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


class OriginalMissing(OriginalUnavailable, FileNotFoundError):
    """The original no longer exists in any source.

    Also a :class:`FileNotFoundError`, so upstream code that handles a missing
    original (e.g. answering 404 on downloads) handles it the same way.
    """


class SourceTemporarilyUnavailable(OriginalUnavailable, APIException):
    """At least one source could not be reached, is throttling or needs a new
    sign-in (#44).

    A DRF ``APIException``: API views answer 503 with ``Retry-After``;
    ``sources.middleware`` does the same for plain Django views (share
    links). The response never contains adapter messages, they are logged.
    """

    status_code = 503
    default_detail = _(
        "The source of this document is temporarily unavailable. Try again later.",
    )
    default_code = "source_unavailable"

    def __init__(
        self,
        document: Document,
        errors: list[tuple[str, Exception]],
        *,
        retry_after: int,
    ) -> None:
        OriginalUnavailable.__init__(self, document, errors)
        self.detail = ErrorDetail(str(self.default_detail), self.default_code)
        #: Seconds; DRF's exception handler turns it into ``Retry-After``.
        self.wait = retry_after


#: Retry-After when the source gives no hint.
DEFAULT_RETRY_AFTER_SECONDS = 60

#: Errors meaning "this file is gone" rather than "try again later".
MISSING_ERRORS: tuple[type[Exception], ...] = (ItemNotFound, FileNotFoundError)


def unavailable(
    document: Document,
    errors: list[tuple[str, Exception]],
) -> OriginalUnavailable:
    """The exception for a document none of whose locations could be read.

    Missing only if every location reported the file as gone (or there is no
    present location); any other error means the file may well exist.
    """
    transient = [exc for _, exc in errors if not isinstance(exc, MISSING_ERRORS)]
    if not transient:
        return OriginalMissing(document, errors)
    hints = [
        exc.retry_after
        for exc in transient
        if isinstance(exc, Throttled) and exc.retry_after
    ]
    retry_after = math.ceil(max(hints)) if hints else DEFAULT_RETRY_AFTER_SECONDS
    return SourceTemporarilyUnavailable(document, errors, retry_after=retry_after)


def _location_failed(
    location: DocumentLocation,
    exc: Exception,
    errors: list[tuple[str, Exception]],
) -> None:
    logger.warning("Cannot read %s, trying next location: %s", location, exc)
    errors.append((str(location), exc))
    if isinstance(exc, AuthExpired):
        _mark_reauth_required(location, exc)


def _mark_reauth_required(location: DocumentLocation, exc: AuthExpired) -> None:
    """Show the account as "Sign-in required", as a failed sync does."""
    from sources.models import SourceAccount

    SourceAccount.objects.filter(pk=location.drive.account_id).update(
        status=SourceAccount.Status.REAUTH_REQUIRED,
        status_message=str(exc),
    )


def is_external(document: Document) -> bool:
    """Whether the document's original lives in a source (not in MEDIA_ROOT).

    A document with a stored original (``filename`` set) is read from
    MEDIA_ROOT even if it has locations, e.g. one imported with
    ``--store-external-originals``. This also spares the query for all
    upstream documents.
    """
    if document.pk is None or document.filename:
        return False
    return has_locations(document)


def _readable_locations(document: Document) -> Iterable[DocumentLocation]:
    """The present locations that hold the content of ``document``.

    The locations of a versioned document belong to its root. The file in the
    source is the newest version; older ones no longer exist anywhere.
    """
    if document.root_document_id is None:
        return present_locations(document)
    root = document.root_document
    if newest_version(root).pk != document.pk:
        return ()
    return present_locations(root)


# --------------------------------------------------------------------------
# Local path
# --------------------------------------------------------------------------


@contextmanager
def original_file(document: Document) -> Iterator[Path]:
    """Yield a local, read-only path to the original of ``document``.

    Upstream documents: ``document.source_path`` itself, nothing is copied.
    External documents: the adapter's ``fetch`` of the file in the
    source (or the fetched-originals cache, if enabled). Raises
    :class:`OriginalUnavailable` if it can't be read.
    """
    if not is_external(document):
        yield Path(document.source_path)
        return

    errors: list[tuple[str, Exception]] = []
    with ExitStack() as stack:
        path: Path | None = None
        for location in _readable_locations(document):
            try:
                path = stack.enter_context(_fetch_location(location))
            except FALLBACK_ERRORS as exc:
                _location_failed(location, exc, errors)
                continue
            break
        if path is None:
            raise unavailable(document, errors)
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
# Leases: local copies for call sites without a ``with`` block
# --------------------------------------------------------------------------

#: Subdirectory of the temp dir with leased copies.
LEASES_DIR = "leases"
#: Leases not released by then (e.g. a crashed worker) are removed.
LEASE_MAX_AGE_SECONDS = 6 * 3600

_leases: dict[tuple[int, int, str], Path] = {}
_leases_lock = threading.Lock()


def local_original(document: Document, *, missing_ok: bool = False) -> Path:
    """Local path to the original of ``document``, for upstream call sites.

    Upstream documents: ``document.source_path``, nothing is copied.
    External documents: a private copy below ``<tmp>/leases``. The copy stays
    until :func:`release_leases` runs for the current thread (connected to the
    end of every Celery task and HTTP request) or it is older than
    :data:`LEASE_MAX_AGE_SECONDS`. Repeated calls for the same document in the
    same thread return the same copy, so a call site may call this several
    times without fetching the file again.

    The copy is never the original itself, so parsers can't change it.
    If no location can be read, :class:`OriginalUnavailable` is raised, or,
    with ``missing_ok``, ``document.source_path`` is returned, which does not
    exist and makes upstream code behave as for a missing file.
    """
    if not is_external(document):
        return Path(document.source_path)
    key = (threading.get_ident(), document.pk, document.checksum or "")
    with _leases_lock:
        leased = _leases.get(key)
    if leased is not None and leased.is_file():
        return leased
    _prune_leases()
    try:
        with original_file(document) as fetched:
            folder = conf.tmp_dir() / LEASES_DIR / uuid.uuid4().hex
            folder.mkdir(parents=True)
            leased = folder / (fetched.name or "original")
            shutil.copyfile(fetched, leased)
    except OriginalUnavailable:
        if missing_ok:
            return Path(document.source_path)
        raise
    with _leases_lock:
        _leases[key] = leased
    return leased


def release_leases(**kwargs) -> int:
    """Remove the leased copies of the current thread; returns their number.

    Signature fits Django and Celery signal receivers.
    """
    thread = threading.get_ident()
    with _leases_lock:
        keys = [key for key in _leases if key[0] == thread]
        paths = [_leases.pop(key) for key in keys]
    for path in paths:
        shutil.rmtree(path.parent, ignore_errors=True)
    return len(paths)


def releases_leases(func: Callable[P, R]) -> Callable[P, R]:
    """Decorator: release the thread's leases when ``func`` returns or raises.

    For code that uses :func:`local_original` outside a Celery task or HTTP
    request, e.g. the worker processes of a management command.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return func(*args, **kwargs)
        finally:
            release_leases()

    return wrapper


def resolve_original(document: object, path: Path | None) -> Path | None:
    """``path`` if it is a file, else the leased original of an indexed document.

    For upstream code that receives the original's path from its caller, e.g.
    workflow actions: during consumption the path is the working copy, but
    for existing documents it is ``source_path``, which an indexed document
    doesn't have.
    """
    from documents.models import Document

    if path is not None and Path(path).is_file():
        return Path(path)
    if isinstance(document, Document):
        return local_original(document)
    return path


def _prune_leases() -> None:
    """Remove leases older than :data:`LEASE_MAX_AGE_SECONDS` (any thread)."""
    folder = conf.tmp_dir() / LEASES_DIR
    if not folder.is_dir():
        return
    _cleanup_borrowed(folder, time.time(), LEASE_MAX_AGE_SECONDS)
    with _leases_lock:
        for key in [k for k, path in _leases.items() if not path.exists()]:
            del _leases[key]


# --------------------------------------------------------------------------
# Stream
# --------------------------------------------------------------------------


def open_original(document: Document) -> BinaryIO:
    """Open the original of ``document`` as a binary stream (caller closes it)."""
    if not is_external(document):
        return Path(document.source_path).open("rb")
    errors: list[tuple[str, Exception]] = []
    for location in _readable_locations(document):
        try:
            adapter = location.drive.get_adapter()
            return adapter.open_stream(location.as_item())
        except FALLBACK_ERRORS as exc:
            _location_failed(location, exc, errors)
    raise unavailable(document, errors)


def original_size(document: Document) -> int | None:
    """Size of the original in bytes, ``None`` if unknown or missing.

    External documents: the size the source reported
    during the last sync, nothing is fetched.
    """
    if not is_external(document):
        path = Path(document.source_path)
        return path.stat().st_size if path.is_file() else None
    location = next(iter(_readable_locations(document)), None)
    return location.size if location is not None else None


def stream_size(stream: BinaryIO) -> int | None:
    """Total size of a stream from :func:`open_original`, if the adapter knows it.

    Streams of remote adapters are not seekable, so Django's ``FileResponse``
    can't determine a ``Content-Length`` itself.
    """
    for candidate in (stream, getattr(stream, "raw", None)):
        size = getattr(candidate, "size", None)
        if isinstance(size, int) and not isinstance(size, bool):
            return size
    return None


def complete_file_response(response, stream: BinaryIO) -> None:
    """Add ``Content-Length`` to a ``FileResponse`` of a remote stream."""
    if "Content-Length" in response:
        return
    size = stream_size(stream)
    if size is not None:
        response["Content-Length"] = str(size)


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
        total = sum(size for _mtime, size, _folder in entries)
        for _mtime, size, folder in sorted(entries):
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


def discard_borrowed_copy(path: Path) -> None:
    """Delete a temporary copy. Refuses anything outside the borrow roots."""
    from sources.consumer import check_borrowed_copy

    check_borrowed_copy(path)
    path.unlink(missing_ok=True)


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
    for consumption (``borrowed/``) are kept for ``borrowed_max_age_seconds``,
    leased copies (``leases/``) for :data:`LEASE_MAX_AGE_SECONDS`.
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
            if entry.name == LEASES_DIR and entry.is_dir() and not entry.is_symlink():
                removed += _cleanup_borrowed(entry, now, LEASE_MAX_AGE_SECONDS)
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
