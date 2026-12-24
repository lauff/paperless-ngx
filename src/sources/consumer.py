"""Index-only consumption: the original is only borrowed.

A file from a source is consumed through the regular upstream consumer, with
three differences:

* the consumer gets a **temporary copy** (below ``SOURCES_TMP_DIR`` or
  ``SCRATCH_DIR``), never a path inside a source. Everything upstream does
  with its input file (pre-consume scripts, duplicate handling, deleting the
  input after success) therefore only ever touches that copy;
* no copy of the original is stored under ``ORIGINALS_DIR``: the document
  keeps ``filename = None``. Archive and thumbnail are stored as usual;
* the ``DocumentLocation`` that points to the file in the source is created
  in the same transaction as the document, so a failed consumption leaves no
  location behind and consuming the same source item twice fails on the
  unique (drive, external ID) constraint instead of creating a second row.

Upstream hooks (all marked ``FORK(sources)``):

* ``ConsumableDocument.source_location`` carries a :class:`LocationSpec`
  as a plain dict (picklable, no import of fork code in upstream modules);
* ``documents.tasks.consume_file`` calls :func:`index_only_plugins`;
* ``ConsumerPlugin.run`` skips writing the original and calls
  :func:`attach_location`;
* ``ConsumerPreflightPlugin.run`` skips upstream's check for duplicates: every
  file in a source is a document of its own (#188), whatever
  ``PAPERLESS_CONSUMER_DELETE_DUPLICATES`` says;
* ``ConsumerPlugin.run`` calls :func:`refine_mime_type` after the content
  based detection.
"""

from __future__ import annotations

import dataclasses
import logging
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings

from documents.plugins.base import AlwaysRunPluginMixin
from documents.plugins.base import ConsumeTaskPlugin
from documents.plugins.base import NoCleanupPluginMixin
from documents.plugins.base import NoSetupPluginMixin
from documents.plugins.base import StopConsumeTaskError
from sources import conf
from sources.exceptions import SourceError

if TYPE_CHECKING:
    import datetime
    from collections.abc import Sequence

    from documents.data_models import ConsumableDocument
    from documents.models import Document
    from sources.models import DocumentLocation


logger = logging.getLogger("paperless.sources.consumer")

#: Types libmagic reports when it cannot tell what a file is, e.g. Office
#: files written by tools other than Office (their ZIP entries are in an
#: order libmagic does not recognize).
GENERIC_MIME_TYPES = frozenset(
    {
        "application/octet-stream",
        "application/zip",
        "application/x-zip-compressed",
    },
)


class IndexOnlyError(SourceError):
    """An index-only consumption request is invalid; nothing was consumed."""


@dataclasses.dataclass(frozen=True)
class LocationSpec:
    """Where the consumed file lives in its source.

    Passed to the consumer as ``ConsumableDocument.source_location`` via
    :meth:`as_dict`, stored as a ``DocumentLocation`` once the document exists.
    """

    drive_id: int
    path: str
    external_id: str = ""
    etag: str = ""
    ctag: str = ""
    size: int | None = None
    source_hash: str = ""
    modified: datetime.datetime | None = None
    # Of the content, if the source or an earlier download told it.
    sha256: str = ""
    # Existing location to update (a new version of an indexed file, or the
    # location of a document that follows its moved file, see sources.moves).
    location_id: int | None = None
    # Token of the backlog row this consumption was dispatched for
    # (sources.backlog); storing the location completes that row.
    pending: str = ""

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def of(cls, location: DocumentLocation) -> LocationSpec:
        """The file an existing location stands for."""
        return cls(
            drive_id=location.drive_id,
            path=location.path,
            external_id=location.external_id,
            etag=location.etag,
            ctag=location.ctag,
            size=location.size,
            source_hash=location.source_hash,
            modified=location.modified,
            sha256=location.sha256,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LocationSpec:
        if not isinstance(data, dict):
            msg = f"source_location must be a dict, got {type(data).__name__}"
            raise IndexOnlyError(msg)
        known = {field.name for field in dataclasses.fields(cls)}
        unknown = set(data) - known
        if unknown:
            msg = f"Unknown source_location keys: {', '.join(sorted(unknown))}"
            raise IndexOnlyError(msg)
        try:
            spec = cls(**data)
        except TypeError as e:
            raise IndexOnlyError(f"Invalid source_location: {e}") from e
        if not spec.path.startswith("/"):
            msg = f"source_location path must be absolute in the source: {spec.path!r}"
            raise IndexOnlyError(msg)
        return spec


def is_index_only(input_doc: ConsumableDocument) -> bool:
    return getattr(input_doc, "source_location", None) is not None


def refine_mime_type(
    input_doc: ConsumableDocument,
    filename: str,
    mime_type: str,
) -> str:
    """For indexed files with a generic detected type, trust the extension.

    The sync only queues files with a supported extension, so a file named
    ``*.xlsx`` that libmagic calls ``application/octet-stream`` is handed to
    the parser for ``.xlsx`` (Tika) instead of failing as "unsupported".
    A file that is not what its name says then fails in that parser.
    Other consumption (consume folder, mail, API) is unchanged.
    """
    if mime_type not in GENERIC_MIME_TYPES or not is_index_only(input_doc):
        return mime_type
    guessed, encoding = mimetypes.guess_type(filename, strict=False)
    if guessed is None or encoding is not None or guessed == mime_type:
        return mime_type
    logger.debug(
        "Detected %s for %s, using %s from its extension",
        mime_type,
        filename,
        guessed,
    )
    return guessed


def borrow_roots() -> list[Path]:
    """Directories a borrowed (temporary) copy may live in."""
    return [conf.tmp_dir().resolve(), Path(settings.SCRATCH_DIR).resolve()]


def check_borrowed_copy(path: Path) -> None:
    """Refuse to consume anything that is not a temporary copy.

    The upstream consumer deletes its input file after success (and on
    duplicates). For index-only consumption that input must therefore never
    be the original in a source, whatever the caller passed.
    """
    resolved = Path(path).resolve()
    for root in borrow_roots():
        if resolved.is_relative_to(root) and resolved != root:
            return
    roots = ", ".join(str(root) for root in borrow_roots())
    msg = (
        f"Refusing index-only consumption of {resolved}: the input must be a "
        f"temporary copy below {roots}, never the original in a source"
    )
    raise IndexOnlyError(msg)


def _worker_name() -> str:
    """Node name of the Celery worker running the current task."""
    from celery import current_task

    request = getattr(current_task, "request", None)
    return getattr(request, "hostname", None) or ""


class OutdatedPlugin(
    AlwaysRunPluginMixin,
    NoSetupPluginMixin,
    NoCleanupPluginMixin,
    ConsumeTaskPlugin,
):
    """Ends a consumption whose backlog row was queued again meanwhile (#176)."""

    NAME = "OutdatedPlugin"

    def run(self) -> str | None:
        from sources.access import discard_borrowed_copy

        discard_borrowed_copy(Path(self.input_doc.original_file))
        raise StopConsumeTaskError(
            f"{self.input_doc.source_location['path']} was queued again, "
            "skipping this outdated consumption",
        )


def index_only_plugins(
    input_doc: ConsumableDocument,
    plugins: Sequence[type],
) -> list[type]:
    """Validate an index-only request and return the plugins to run.

    Barcode splitting and double-sided collation are skipped: one file in a
    source is exactly one document, and both plugins would consume or replace
    the input file.

    A backlog consumption that is outdated (see :func:`sources.backlog.start`)
    only runs :class:`OutdatedPlugin`.
    """
    from documents.barcodes import BarcodePlugin
    from documents.double_sided import CollatePlugin
    from sources import backlog
    from sources.models import SourceDrive

    spec = LocationSpec.from_dict(input_doc.source_location)
    check_borrowed_copy(input_doc.original_file)
    if spec.pending and not backlog.start(spec.pending, _worker_name()):
        return [OutdatedPlugin]
    if not SourceDrive.objects.filter(
        pk=spec.drive_id,
        removal_requested_at__isnull=True,
    ).exists():
        msg = f"Source drive {spec.drive_id} does not exist or is being removed"
        raise IndexOnlyError(msg)
    skipped = (BarcodePlugin, CollatePlugin)
    return [plugin for plugin in plugins if plugin not in skipped]


def attach_location(
    document: Document,
    input_doc: ConsumableDocument,
) -> DocumentLocation | None:
    """Store the ``DocumentLocation`` of a freshly consumed document.

    Runs inside the consumer's transaction. For a new version (the file
    changed) the location stays on the root document and gets the new checksum.
    A file that was indexed by another consumption meanwhile fails this one,
    so it never ends up with a second document.
    """
    from sources.fileops import file_indexed
    from sources.locations import store_location
    from sources.models import DocumentLocation

    if not is_index_only(input_doc):
        return None
    spec = LocationSpec.from_dict(input_doc.source_location)
    if (
        document.root_document_id is None
        and spec.external_id
        and DocumentLocation.global_objects.filter(
            drive_id=spec.drive_id,
            external_id=spec.external_id,
        ).exists()
    ):
        msg = f"{spec.path} is already indexed"
        raise IndexOnlyError(msg)
    file_indexed(document, spec.path)
    return store_location(
        document,
        LocationSpec(**{**spec.as_dict(), "sha256": document.checksum or ""}),
    )
