"""Export and import of collections with external documents.

Used by upstream's ``document_exporter`` and ``document_importer`` (call sites
marked with ``# FORK(sources)``). See ``_fork/EXPORT.md``.

* The sources tables (accounts, drives, sync states, path rules, ignored
  files, document locations) are written to the manifest like every other
  table, so an import restores every reference (drive, external ID, path).
* Stored credentials are never exported: they are encrypted with this
  installation's secret key and useless elsewhere. Accounts that had
  credentials are imported as "sign-in required" and must be reconnected.
* Sync cursors are dropped, so the first sync after an import is a full
  listing that reconciles the locations with the current state of the source.
* External documents have no stored original. By default the export only
  writes the references; ``--include-external-originals`` fetches each
  original once through its adapter and puts it into the export. Nothing in
  a source is ever written, moved, renamed or deleted.
"""

from __future__ import annotations

import logging
from contextlib import ExitStack
from contextlib import contextmanager
from typing import TYPE_CHECKING
from typing import Any
from typing import Final

from django.apps import apps
from django.utils.translation import gettext_noop

from documents.settings import EXPORTER_FILE_NAME
from documents.utils import compute_checksum
from sources.access import FALLBACK_ERRORS
from sources.access import _fetch_location
from sources.locations import present_locations
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PhotoCheckExemption
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import StoragePathAssignment
from sources.models import StoragePathRule
from sources.models import StoragePathTarget
from sources.models import SyncState
from sources.models import TagTrigger
from sources.models import WorkflowTriggerSourceFilter

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator
    from pathlib import Path

    from django.db.models import Model
    from django.db.models import QuerySet

    from documents.export.sinks import ExportSink
    from documents.models import Document

logger = logging.getLogger("paperless.sources.export")

#: Key in a document's manifest record: the document is external. Its value
#: says whether the original is part of the export (then
#: ``__exported_file_name__`` names it).
EXTERNAL_ORIGINAL: Final[str] = "__external_original__"

#: Status message of accounts imported without their credentials.
REAUTH_MESSAGE: Final[str] = gettext_noop(
    "Imported from an export. Sign in again to resume syncing.",
)

#: Apps whose models must be covered by :data:`EXPORTED_MODELS` or
#: :data:`NOT_EXPORTED_MODELS`. A test fails for a new model in one of these
#: apps until it is added to either list.
SOURCE_APPS: Final[tuple[str, ...]] = (
    "sources",
    "sources_local",
    "sources_onedrive",
    "sources_windows_agent",
)

#: Models that are not exported, with the reason.
NOT_EXPORTED_MODELS: Final[dict[str, str]] = {
    "sources.fileoperation": (
        "work queue; after an import the current targets are recorded again, and "
        "pending uploads keep their stored original, which the exporter exports"
    ),
    "sources_windows_agent.pairingcode": (
        "single use and valid for minutes; a new code is created when pairing"
    ),
    "sources.splitprogress": (
        "progress of a one-time change; an import with documents that stand for "
        "several files starts it again"
    ),
    "sources.photosearch": "progress of a search; it can be started again",
    "sources.photocheck": "result of a search; the next one finds it out again",
    "sources.pendingitem": (
        "transient work queue; rebuilt by the next sync, which re-queues every "
        "file without a location"
    ),
}


def manifest_querysets() -> dict[str, QuerySet[Any]]:
    """The sources tables for the export manifest, keyed by manifest section.

    Soft-deleted locations (of documents in the trash) are included, like the
    trashed documents themselves.
    """
    return {
        "source_accounts": SourceAccount.objects.order_by("pk"),
        "source_drives": SourceDrive.objects.order_by("pk"),
        "source_sync_states": SyncState.objects.order_by("pk"),
        "source_path_rules": PathRule.objects.order_by("pk"),
        "source_ignored_items": IgnoredItem.objects.order_by("pk"),
        "source_photo_exemptions": PhotoCheckExemption.objects.order_by("pk"),
        "source_storage_path_targets": StoragePathTarget.objects.order_by("pk"),
        "source_storage_path_rules": StoragePathRule.objects.order_by("pk"),
        "source_storage_path_assignments": (
            StoragePathAssignment.objects.order_by("pk")
        ),
        "workflow_tag_triggers": TagTrigger.objects.order_by("pk"),
        "source_workflow_trigger_filters": (
            WorkflowTriggerSourceFilter.objects.order_by("pk")
        ),
        "source_deleted_files": DeletedFile.objects.order_by("pk"),
        "document_locations": DocumentLocation.global_objects.order_by("pk"),
        # Windows agent: PCs (without their tokens) and their shared folders,
        # so a PC paired again after the import gets its sources back.
        "windows_agent_devices": apps.get_model(
            "sources_windows_agent",
            "AgentDevice",
        ).objects.order_by("pk"),
        "windows_agent_shares": apps.get_model(
            "sources_windows_agent",
            "AgentShare",
        ).objects.order_by("pk"),
    }


#: Model labels written by :func:`manifest_querysets`.
EXPORTED_MODELS: Final[frozenset[str]] = frozenset(
    {
        "sources.sourceaccount",
        "sources.sourcedrive",
        "sources.syncstate",
        "sources.storagepathtarget",
        "sources.storagepathrule",
        "sources.storagepathassignment",
        "sources.workflowtriggersourcefilter",
        "sources.pathrule",
        "sources.ignoreditem",
        "sources.photocheckexemption",
        "sources.deletedfile",
        "sources.tagtrigger",
        "sources.documentlocation",
        "sources_windows_agent.agentdevice",
        "sources_windows_agent.agentshare",
    },
)


def source_models() -> Iterable[type[Model]]:
    """All models of the sources apps (for the coverage test)."""
    for label in SOURCE_APPS:
        try:
            config = apps.get_app_config(label)
        except LookupError:  # pragma: no cover - app not installed
            continue
        yield from config.get_models()


def prepare_record(record: dict[str, Any]) -> None:
    """Make a serialized sources record portable, in place.

    * Accounts lose their credentials; those that had some must sign in again.
    * Sync states lose their cursor, so the next sync is a full listing.
    * Windows agent PCs lose their device tokens and connection state; they
      must be paired again (same device ID: the PC keeps its sources).
    """
    model = record.get("model")
    fields = record.get("fields", {})
    if model == "sources.sourceaccount":
        if fields.get("encrypted_credentials"):
            fields["status"] = SourceAccount.Status.REAUTH_REQUIRED
            fields["status_message"] = REAUTH_MESSAGE
        fields["encrypted_credentials"] = ""
    elif model == "sources.syncstate":
        fields["cursor"] = None
    elif model == "sources_windows_agent.agentdevice":
        fields["token_hash"] = ""
        fields["previous_token_hash"] = ""
        fields["previous_token_valid_until"] = None
        fields["online"] = False
        fields["paused"] = False
        fields["connected_since"] = None


# --------------------------------------------------------------------------
# Documents
# --------------------------------------------------------------------------


def is_external_document(document: Document) -> bool:
    """Whether ``document`` has no stored original because it lives in a source.

    Also true for a version of an external document: its locations stay on
    the root document. A document with a stored original (``filename`` set)
    is exported like upstream, even if it also has locations.
    """
    if document.filename or document.pk is None:
        return False
    return DocumentLocation.global_objects.filter(
        document_id=document.root_document_id or document.pk,
    ).exists()


@contextmanager
def fetch_external_original(document: Document) -> Iterator[Path | None]:
    """Yield a temporary local copy of an external document's original.

    Tries the present locations of the document (or of its root, for a
    version) in the usual order, but only those that can hold this content:
    the copy must match ``document.checksum``. An older version, whose
    content was replaced in the source, yields ``None``, as does a document
    whose locations are all unreachable. The copy is removed afterwards.
    """
    candidates = present_locations_for(document)
    with ExitStack() as stack:
        found: Path | None = None
        for location in candidates:
            if location.sha256 and location.sha256 != document.checksum:
                continue
            try:
                path = stack.enter_context(_fetch_location(location))
            except FALLBACK_ERRORS as exc:
                logger.warning("Cannot read %s for the export: %s", location, exc)
                continue
            if compute_checksum(path) != document.checksum:
                logger.warning(
                    "%s changed since the last sync, not exported as original "
                    "of document %s",
                    location,
                    document.pk,
                )
                continue
            found = path
            break
        yield found


def present_locations_for(document: Document) -> QuerySet[DocumentLocation]:
    """Present locations of the document, or of its root for a version."""
    if document.root_document_id:
        return present_locations(document.root_document)
    return present_locations(document)


def existing_export_matches(target: Path, document: Document) -> bool:
    """Whether an earlier export already wrote this original to ``target``.

    Lets a repeated export into the same directory skip the download.
    """
    return target.is_file() and compute_checksum(target) == document.checksum


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------


def after_import() -> None:
    """Adapt what an export from an older version contains.

    Documents that stand for several files (#188) are split in the background
    (:mod:`sources.splitting`). Storage paths and documents from before #214 get
    what the update would have given them.
    """
    from sources import storage_assignment
    from sources import storage_rules
    from sources.filters import convert_all_drives_rules

    convert_all_drives_rules()
    storage_rules.add_missing()
    storage_assignment.add_missing()


def accounts_to_reconnect() -> list[SourceAccount]:
    """Accounts that must sign in again (e.g. after an import)."""
    return list(
        SourceAccount.objects.filter(
            status=SourceAccount.Status.REAUTH_REQUIRED,
        ).order_by("name", "pk"),
    )


# --------------------------------------------------------------------------
# Exporter hook
# --------------------------------------------------------------------------


def export_external_document(
    document: Document,
    document_dict: dict[str, Any],
    sink: ExportSink,
    original_arc: str,
    *,
    include_original: bool,
    directory: Path | None = None,
) -> bool:
    """Write an external document's original reference (and maybe the file).

    The manifest record gets :data:`EXTERNAL_ORIGINAL` instead of a file name.
    With ``include_original`` the original is fetched from the source and
    stored at ``original_arc``; the record then names it like upstream. For a
    directory export (``directory``) an identical file from an earlier run is
    kept without fetching it again.

    Returns whether the original is part of the export.
    """
    document_dict.pop(EXPORTER_FILE_NAME, None)
    document_dict[EXTERNAL_ORIGINAL] = False
    if not include_original:
        return False

    if directory is not None and existing_export_matches(
        directory / original_arc,
        document,
    ):
        sink.add_file(
            directory / original_arc,
            original_arc,
            checksum=document.checksum,
        )
    else:
        with fetch_external_original(document) as path:
            if path is None:
                return False
            sink.add_file(path, original_arc, checksum=document.checksum)

    document_dict[EXPORTER_FILE_NAME] = original_arc
    document_dict[EXTERNAL_ORIGINAL] = True
    return True


# --------------------------------------------------------------------------
# Importer hooks
# --------------------------------------------------------------------------


def is_external_record(record: dict[str, Any]) -> bool:
    """Whether a document manifest record describes an external document."""
    return record.get(EXTERNAL_ORIGINAL) is not None


def original_to_import(
    record: dict[str, Any],
    *,
    store_external: bool,
) -> str | None:
    """Export-relative name of the original the importer stores, or ``None``.

    Upstream documents: always their original. External documents: none,
    they stay indexed in their sources; with ``store_external`` an original
    that is part of the export becomes the document's stored original.
    """
    if not is_external_record(record):
        return record[EXPORTER_FILE_NAME]
    if store_external and record.get(EXTERNAL_ORIGINAL):
        return record.get(EXPORTER_FILE_NAME)
    return None


def adopt_original(document: Document) -> None:
    """Give an imported external document a stored original's file name.

    The document then behaves like an upstream document with additional
    locations: it is read from MEDIA_ROOT, and a deleted source file no longer
    moves it to the trash.
    """
    from documents.file_handling import generate_unique_filename
    from documents.models import Document

    filename = str(generate_unique_filename(document))
    Document.global_objects.filter(pk=document.pk).update(filename=filename)
    document.filename = filename
