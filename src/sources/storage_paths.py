"""Storage location of storage paths (#187): where their files go.

A storage path has one of three locations: the current one (default), a source,
or paperless' own storage. It is stored in :class:`~sources.models.StoragePathTarget`,
so upstream's ``StoragePath`` and ``/api/storage_paths/`` stay as they are.

The path of a storage path with a source as location decides where files go in
that source. Only users who may select the source can therefore point a storage
path to it or change such a path, also through upstream's endpoint
(:func:`check_path_change`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.utils.translation import gettext as _
from rest_framework.exceptions import PermissionDenied

from documents.models import PaperlessTask
from documents.models import StoragePath
from sources import ownership
from sources.models import SourceDrive
from sources.models import StoragePathTarget

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.auth.models import User

Location = StoragePathTarget.Location
Review = StoragePathTarget.Review


def target_of(storage_path: StoragePath) -> StoragePathTarget | None:
    """The stored location; ``None`` means the current location."""
    return (
        StoragePathTarget.objects.select_related("drive__account")
        .filter(storage_path=storage_path)
        .first()
    )


def split_short_name(path: str) -> tuple[str, str] | None:
    """``"business/Invoices/{{ title }}"`` as ``("business", "Invoices/…")``.

    ``None`` if the first segment is not fixed or nothing follows it.
    """
    first, separator, rest = path.strip().lstrip("/").partition("/")
    rest = rest.lstrip("/")
    if not separator or not first or not rest or set(first) & set("{}%#\\"):
        return None
    return first, rest


def suggestion(target: StoragePathTarget) -> tuple[SourceDrive, str] | None:
    """Source and path that a path starting with a short name may stand for."""
    if target.review != Review.CANDIDATE:
        return None
    split = split_short_name(target.storage_path.path)
    if split is None:
        return None
    short_name, path = split
    drive = SourceDrive.objects.filter(short_name=short_name).first()
    return (drive, path) if drive is not None else None


def check_may_change(user: User, storage_path: StoragePath) -> None:
    """Refuse changes to where files of a source go without access to it."""
    target = target_of(storage_path)
    if (
        target is not None
        and target.drive is not None
        and not ownership.may_select(user, target.drive)
    ):
        raise PermissionDenied(
            _("This storage path belongs to a source that you may not select."),
        )


def change(
    storage_path: StoragePath,
    *,
    path: str | None = None,
    location: str | None = None,
    drive: SourceDrive | None = None,
) -> StoragePathTarget:
    """Change path and location together, so no file goes to a target in between.

    Settles the review after the update as well.
    """
    with transaction.atomic():
        storage_path = StoragePath.objects.select_for_update().get(pk=storage_path.pk)
        target, _created = StoragePathTarget.objects.get_or_create(
            storage_path=storage_path,
        )
        before = (storage_path.path, target.location, target.drive_id)
        if path is not None:
            storage_path.path = path
            storage_path.save(update_fields=["path"])
        if location is not None:
            target.location = location
            target.drive = drive if location == Location.SOURCE else None
            target.removed_drive_name = ""
        target.review = Review.NONE
        target.original_path = ""
        target.save()
        if before != (storage_path.path, target.location, target.drive_id):
            _update_documents(storage_path)
    return target


def _update_documents(storage_path: StoragePath) -> None:
    """Re-evaluate the documents, as upstream does when the path changes."""
    from documents.tasks import bulk_update_documents

    document_ids = list(storage_path.documents.values_list("pk", flat=True))
    if document_ids:
        transaction.on_commit(
            lambda: bulk_update_documents.apply_async(
                kwargs={"document_ids": document_ids},
                headers={"trigger_source": PaperlessTask.TriggerSource.SYSTEM},
            ),
        )


def names_of_drives(drive_ids: Iterable[int]) -> list[str]:
    """Storage paths whose location is one of these drives."""
    return list(
        StoragePath.objects.filter(source_target__drive_id__in=list(drive_ids))
        .order_by("name")
        .values_list("name", flat=True),
    )


def check_path_change(user: User, serializer: Any) -> None:
    """For upstream's ``StoragePathViewSet``: protects paths into a source.

    The matching fields decide which files go there (#214).
    """
    if any(
        serializer.validated_data.get(name, getattr(serializer.instance, name))
        != getattr(serializer.instance, name)
        for name in ("path", "match", "matching_algorithm", "is_insensitive")
    ):
        check_may_change(user, serializer.instance)
