"""Splitting documents that stand for several files (#188).

Until #188, files with the same content shared one document with several
locations. Now every file is a document of its own, so the copies of existing
documents get one: once after the update, and again after importing an export
from before.

* **Who keeps the original document** (ID, links, older versions, history,
  share links, archive serial number): the file stored by paperless, if there
  is one, else the copy that was used for downloads (highest priority). Every
  other copy that still exists gets a new document.
* **The new document is a copy** of the metadata, text, archive PDF and
  thumbnail. Nothing is downloaded or recognized again.
* **No events.** No workflow, matching, notification or file move starts, and
  no file in a source is touched.
* **Resumable.** Each copy is split off in its own transaction, and what is
  left to do is always read from the locations themselves. Syncs, uploads and
  removals wait until it is done (:func:`in_the_way`).
"""

from __future__ import annotations

import datetime
import logging
import shutil
import time
from typing import TYPE_CHECKING
from typing import Final

from django.db import transaction
from django.db.models import Count
from django.db.models import Q
from django.utils import timezone
from filelock import FileLock
from filelock import Timeout

from documents.file_handling import create_source_path_directory
from documents.file_handling import generate_unique_filename
from documents.media_lock import media_lock
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentBarcode
from documents.models import Note
from documents.permissions import get_permission_grantees
from documents.permissions import set_permissions_for_objects
from documents.utils import copy_file_with_basic_stats
from sources import conf
from sources.models import DocumentLocation
from sources.models import SplitProgress
from sources.ownership import document_permissions
from sources.ownership import has_grants
from sources.versions import newest_version

if TYPE_CHECKING:
    from pathlib import Path

    from django.db.models import Model
    from django.db.models import QuerySet

logger = logging.getLogger("paperless.sources.splitting")

#: Seconds one task run works before it queues itself again.
TIME_BUDGET = 300.0
#: How long the result is shown after the last document was split.
SHOW_RESULT = datetime.timedelta(days=30)

#: Results of :func:`run`.
DONE = "done"
NOTHING = "nothing to do"
BUSY = "busy"
CONTINUE = "continue"

#: Fields of the file itself; from the newest version of the document.
CONTENT_FIELDS: Final = frozenset(
    {"content", "mime_type", "checksum", "archive_checksum", "page_count"},
)
#: Fields a new document does not get from the original one.
OWN_FIELDS: Final = frozenset(
    {
        "id",
        "filename",
        "archive_filename",
        "original_filename",
        "archive_serial_number",
        "root_document",
        "version_index",
        "version_label",
        "deleted_at",
        "restored_at",
        "transaction_id",
    },
)


# --------------------------------------------------------------------------
# What is left to do
# --------------------------------------------------------------------------


def _existing() -> QuerySet[DocumentLocation]:
    return (
        DocumentLocation.global_objects.exclude(
            status=DocumentLocation.Status.DELETED,
        )
        .exclude(document_id__in=_skipped())
        .order_by()
    )


def _skipped() -> list[int]:
    progress = SplitProgress.objects.first()
    return progress.skipped if progress else []


def _with_stored_file() -> QuerySet:
    """Documents with a stored original and a file in a source."""
    return _existing().filter(document__filename__gt="").values("document_id")


def _with_several_files() -> QuerySet:
    return (
        _existing()
        .values("document_id")
        .annotate(files=Count("pk"))
        .filter(files__gt=1)
    )


def in_the_way() -> bool:
    """Whether documents still have to be split before anything else runs."""
    return _with_several_files().exists() or _with_stored_file().exists()


def _count() -> int:
    """Number of files that need a document of their own."""
    stored = set(_with_stored_file().values_list("document_id", flat=True))
    several = dict(_with_several_files().values_list("document_id", "files"))
    return sum(
        several.get(document_id, 1) - (document_id not in stored)
        for document_id in stored | set(several)
    )


def _next() -> DocumentLocation | None:
    """The next file that needs a document of its own."""
    document_id = (
        _with_several_files()
        .order_by("document_id")
        .values_list("document_id", flat=True)
        .first()
        or _with_stored_file()
        .order_by("document_id")
        .values_list("document_id", flat=True)
        .first()
    )
    if document_id is None:
        return None
    # The first one keeps the document: the copy used for downloads so far.
    ordered = (
        DocumentLocation.global_objects.filter(document_id=document_id)
        .exclude(status=DocumentLocation.Status.DELETED)
        .select_related("drive", "drive__account")
        .order_by("-drive__active", "drive__priority", "drive_id", "pk")
    )
    return ordered.last()


# --------------------------------------------------------------------------
# Working
# --------------------------------------------------------------------------


def _lock() -> FileLock:
    folder = conf.state_dir() / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / "splitting.lock"))


def run(*, budget: float = TIME_BUDGET) -> str:
    """Split documents until none is left or the time is used up."""
    if not in_the_way():
        return _finish()
    lock = _lock()
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return BUSY
    try:
        return _run_locked(time.monotonic() + budget)
    finally:
        lock.release()


def _run_locked(deadline: float) -> str:
    progress = SplitProgress.objects.first()
    if progress is None or progress.finished_at is not None:
        progress = SplitProgress(pk=1, total=_count(), started_at=timezone.now())
        progress.save()
        logger.info("Creating documents for %s copies of files", progress.total)
    while (location := _next()) is not None:
        if time.monotonic() >= deadline:
            return CONTINUE
        original_id = location.document_id
        try:
            document = split_off(location)
        except OSError:
            # Disk full or storage gone: try again later, it affects them all.
            raise
        except Exception:
            # One broken document must not keep all sources from syncing.
            logger.exception("Could not split document %s, skipping it", original_id)
            progress.skipped = [*progress.skipped, original_id]
        else:
            progress.done += 1
            logger.info(
                "Document %s now stands for %s, which was a copy in document %s",
                document.pk,
                location,
                original_id,
            )
        progress.save()
    return _finish()


def _finish() -> str:
    finished = SplitProgress.objects.filter(finished_at__isnull=True).update(
        finished_at=timezone.now(),
    )
    return DONE if finished else NOTHING


def progress() -> SplitProgress | None:
    """The running split, or the last one for a while after it ended."""
    current = SplitProgress.objects.first()
    if current is None or (
        current.finished_at is not None
        and timezone.now() - current.finished_at > SHOW_RESULT
    ):
        return None
    return current


# --------------------------------------------------------------------------
# One document
# --------------------------------------------------------------------------


def split_off(location: DocumentLocation) -> Document:
    """Give the file ``location`` a document of its own. Returns it."""
    created_files: list[Path] = []
    try:
        with transaction.atomic():
            original = Document.global_objects.select_for_update().get(
                pk=location.document_id,
            )
            content = newest_version(original)
            new = _copy_fields(original, content, location)
            _copy_tags(original, new)
            _copy_custom_fields(original, new)
            _copy_related(Note, original, new)
            _copy_related(DocumentBarcode, content, new)
            _set_permissions(original, new, location)
            _move_location(location, new)
            _copy_files(content, new, created_files)
            # Records of files that are gone say nothing about this document.
            DocumentLocation.global_objects.filter(
                document=original,
                status=DocumentLocation.Status.DELETED,
            ).delete()
            if original.deleted_at is not None:
                new.delete()
                Document.global_objects.filter(pk=new.pk).update(
                    deleted_at=original.deleted_at,
                )
            else:
                _add_to_indexes(new)
    except BaseException:
        for path in created_files:
            path.unlink(missing_ok=True)
        raise
    return new


def _copy_fields(
    original: Document,
    content: Document,
    location: DocumentLocation,
) -> Document:
    values = {
        field.attname: getattr(
            content if field.name in CONTENT_FIELDS else original,
            field.attname,
        )
        for field in Document._meta.concrete_fields
        if field.name not in OWN_FIELDS and not field.generated
    }
    new = Document(**values, original_filename=location.file_name)
    new.save()
    return new


def _copy_tags(original: Document, new: Document) -> None:
    # Not through the manager: its signals would move files and start workflows.
    through = Document.tags.through
    through.objects.bulk_create(
        through(document_id=new.pk, tag_id=tag_id)
        for tag_id in through.objects.filter(document_id=original.pk).values_list(
            "tag_id",
            flat=True,
        )
    )


def _related(model: type[Model], document: Document) -> QuerySet:
    """Rows that belong to the document, also if it is in the trash."""
    if not hasattr(model, "global_objects"):
        return model.objects.filter(document=document)
    rows = model.global_objects.filter(document=document)
    if document.deleted_at is None:
        return rows.filter(deleted_at__isnull=True)
    return rows.filter(
        Q(deleted_at__isnull=True) | Q(transaction_id=document.transaction_id),
    )


def _clone(row: Model, new: Document) -> Model:
    values = {
        field.attname: getattr(row, field.attname)
        for field in row._meta.concrete_fields
        if not field.primary_key
        and not field.generated
        and field.name
        not in {"document", "deleted_at", "restored_at", "transaction_id"}
    }
    return type(row)(**values, document_id=new.pk)


def _copy_related(model: type[Model], source: Document, new: Document) -> None:
    model._base_manager.bulk_create(
        [_clone(row, new) for row in _related(model, source).order_by("pk")],
    )


def _copy_custom_fields(original: Document, new: Document) -> None:
    rows = list(
        _related(CustomFieldInstance, original).select_related("field").order_by("pk"),
    )
    CustomFieldInstance.objects.bulk_create([_clone(row, new) for row in rows])
    for row in rows:
        if row.field.data_type != CustomField.FieldDataType.DOCUMENTLINK:
            continue
        # A link is stored on both documents.
        counterparts = CustomFieldInstance.global_objects.select_for_update().filter(
            field_id=row.field_id,
            document_id__in=row.value_document_ids or [],
        )
        for counterpart in counterparts:
            linked = counterpart.value_document_ids or []
            if new.pk not in linked:
                CustomFieldInstance.global_objects.filter(pk=counterpart.pk).update(
                    value_document_ids=[*linked, new.pk],
                )


def _set_permissions(
    original: Document,
    new: Document,
    location: DocumentLocation,
) -> None:
    """Those of the copy's source, or of the original if it has none."""
    permissions = document_permissions(location.drive)
    if permissions is not None and (
        permissions.owner_id is not None or has_grants(permissions)
    ):
        Document.objects.filter(pk=new.pk).update(owner_id=permissions.owner_id)
        new.owner_id = permissions.owner_id
        grants = permissions.grants
    else:
        grants = get_permission_grantees(Document, [original.pk])[original.pk]
    set_permissions_for_objects(grants, Document, [new.pk])


def _move_location(location: DocumentLocation, new: Document) -> None:
    location.document = new
    location.deleted_at = None
    location.restored_at = None
    location.transaction_id = None
    location.save(
        update_fields=["document", "deleted_at", "restored_at", "transaction_id"],
    )


def _copy_files(content: Document, new: Document, created: list[Path]) -> None:
    with media_lock():
        if content.has_archive_version and content.archive_path.is_file():
            new.archive_filename = str(
                generate_unique_filename(new, archive_filename=True),
            )
            create_source_path_directory(new.archive_path)
            created.append(new.archive_path)
            copy_file_with_basic_stats(content.archive_path, new.archive_path)
        else:
            new.archive_checksum = None
        Document.objects.filter(pk=new.pk).update(
            archive_filename=new.archive_filename,
            archive_checksum=new.archive_checksum,
        )
        if content.thumbnail_path.is_file():
            created.append(new.thumbnail_path)
            shutil.copyfile(content.thumbnail_path, new.thumbnail_path)


def _add_to_indexes(new: Document) -> None:
    from sources.tasks import index_split_document

    transaction.on_commit(lambda: index_split_document.delay(new.pk))
