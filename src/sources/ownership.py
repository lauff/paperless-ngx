"""Owner and permissions of sources, and passing them on to documents (#179).

An account has an owner plus users and groups with view and change permission
(guardian object permissions on the account). A drive uses those of its account
or, without ``inherit_permissions``, its own. They mean two things:

* **Documents.** A new document starts with the owner and permissions of its
  source (:func:`set_initial_permissions`); workflows run afterwards. A
  document whose file moves to another source is shared with that source's
  people (:func:`share_with_source`). Changing the
  settings later affects existing documents only on request (:func:`apply`).
* **Settings.** The owner may change the permissions of the source, besides
  the sources admins. View or change permission on a source gives no access to
  the source itself.

Sharing only ever adds permissions and never replaces an owner, so nothing set
by hand is lost. A document without an owner is visible to everybody and stays
that way when it is merely shared.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from guardian.models import GroupObjectPermission
from guardian.models import UserObjectPermission
from guardian.shortcuts import get_objects_for_user

from documents.models import Document
from documents.permissions import PERMISSION_ACTIONS
from documents.permissions import get_permission_grantees
from documents.permissions import set_permissions_for_objects
from sources.models import DocumentLocation
from sources.models import SourceAccount
from sources.models import SourceDrive

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from documents.data_models import DocumentMetadataOverrides
    from documents.permissions import PermissionAction
    from documents.permissions import PermissionGrantees
    from documents.permissions import PermissionsSpec

#: Documents changed in one transaction by :func:`apply`.
BATCH_SIZE = 500


@dataclass(frozen=True)
class SourcePermissions:
    owner_id: int | None
    #: ``{"view": {"users": [...], "groups": [...]}, "change": {...}}``
    grants: dict[PermissionAction, PermissionGrantees]


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def is_sources_admin(user: User | None) -> bool:
    """Staff or superuser: manages all sources."""
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and (user.is_staff or user.is_superuser),
    )


def accounts_of(user: User) -> QuerySet[SourceAccount]:
    """Accounts whose permissions the user may change."""
    accounts = SourceAccount.objects.all()
    return accounts if is_sources_admin(user) else accounts.filter(owner=user)


def drives_of(user: User) -> QuerySet[SourceDrive]:
    """Drives whose permissions the user may change.

    The owner of an account may change all its drives: they are read with the
    owner's credentials.
    """
    drives = SourceDrive.objects.all()
    if is_sources_admin(user):
        return drives
    return drives.filter(
        Q(account__owner=user) | Q(inherit_permissions=False, owner=user),
    )


def selectable_drives(user: User) -> QuerySet[SourceDrive]:
    """Drives the user may choose as storage location of a storage path (#187).

    Those the user owns or has change permission on.
    """
    drives = drives_of(user)
    if is_sources_admin(user):
        return drives
    changeable = {
        model: get_objects_for_user(
            user,
            f"sources.change_{model._meta.model_name}",
            model,
            with_superuser=False,
            accept_global_perms=False,
        ).values("pk")
        for model in (SourceAccount, SourceDrive)
    }
    return SourceDrive.objects.filter(
        Q(pk__in=drives.values("pk"))
        | Q(inherit_permissions=True, account__in=changeable[SourceAccount])
        | Q(inherit_permissions=False, pk__in=changeable[SourceDrive]),
    )


def may_select(user: User, drive: SourceDrive) -> bool:
    return selectable_drives(user).filter(pk=drive.pk).exists()


def settings_holder(source: SourceAccount | SourceDrive) -> SourceAccount | SourceDrive:
    """The object whose owner and permissions apply to ``source``."""
    if isinstance(source, SourceDrive) and source.inherit_permissions:
        return source.account
    return source


def stored_permissions(source: SourceAccount | SourceDrive) -> SourcePermissions:
    """Owner and permissions that apply to ``source``, confirmed or not."""
    holder = settings_holder(source)
    grants = get_permission_grantees(type(holder), [holder.pk])[holder.pk]
    return SourcePermissions(owner_id=holder.owner_id, grants=grants)


def is_confirmed(source: SourceAccount | SourceDrive) -> bool:
    """Whether the permissions of ``source`` are passed on to documents."""
    holder = settings_holder(source)
    return isinstance(holder, SourceDrive) or holder.permissions_confirmed


def document_permissions(drive: SourceDrive) -> SourcePermissions | None:
    """What documents of ``drive`` get; ``None`` = not confirmed yet."""
    return stored_permissions(drive) if is_confirmed(drive) else None


def save_permissions(
    source: SourceAccount | SourceDrive,
    *,
    owner_id: int | None,
    grants: PermissionsSpec,
) -> None:
    """Store owner and permissions on ``source`` itself and confirm them."""
    with transaction.atomic():
        source.owner_id = owner_id
        fields = ["owner"]
        if isinstance(source, SourceDrive):
            source.inherit_permissions = False
            fields.append("inherit_permissions")
        else:
            source.permissions_confirmed = True
            fields += ["permissions_confirmed", "modified"]
        source.save(update_fields=fields)
        set_permissions_for_objects(grants, type(source), [source.pk])


def inherit_permissions(drive: SourceDrive) -> None:
    """Use the permissions of the account again."""
    with transaction.atomic():
        drive.owner = None
        drive.inherit_permissions = True
        drive.save(update_fields=["owner", "inherit_permissions"])
        remove_grants(drive)


def remove_grants(source: SourceAccount | SourceDrive) -> None:
    """Delete the permissions stored for ``source`` (guardian has no FK)."""
    ctype = ContentType.objects.get_for_model(type(source))
    for model in (UserObjectPermission, GroupObjectPermission):
        model.objects.filter(content_type=ctype, object_pk=str(source.pk)).delete()


# --------------------------------------------------------------------------
# Documents
# --------------------------------------------------------------------------


def set_initial_permissions(
    overrides: DocumentMetadataOverrides,
    drive: SourceDrive,
) -> None:
    """Let a document that is about to be consumed start with those of ``drive``."""
    permissions = document_permissions(drive)
    if permissions is None:
        return
    overrides.owner_id = permissions.owner_id
    overrides.view_users = list(permissions.grants["view"]["users"])
    overrides.view_groups = list(permissions.grants["view"]["groups"])
    overrides.change_users = list(permissions.grants["change"]["users"])
    overrides.change_groups = list(permissions.grants["change"]["groups"])


def has_grants(permissions: SourcePermissions) -> bool:
    """Whether any user or group has a permission."""
    return any(
        permissions.grants[action][kind]
        for action in PERMISSION_ACTIONS
        for kind in ("users", "groups")
    )


def _share(permissions: SourcePermissions, document_ids: list[int]) -> bool:
    """Add the permissions to the documents; the source's owner may change them."""
    if has_grants(permissions):
        set_permissions_for_objects(
            permissions.grants,
            Document,
            document_ids,
            merge=True,
        )
    others: list[int] = []
    if permissions.owner_id is not None:
        others = list(
            Document.objects.filter(pk__in=document_ids)
            .exclude(owner_id=permissions.owner_id)
            .values_list("pk", flat=True),
        )
        set_permissions_for_objects(
            {"change": {"users": [permissions.owner_id]}},
            Document,
            others,
            merge=True,
        )
    return has_grants(permissions) or bool(others)


def share_with_source(document: Document, drive_id: int) -> None:
    """The file of an existing document now lies in this drive."""
    drive = SourceDrive.objects.select_related("account").filter(pk=drive_id).first()
    if drive is None:  # removed meanwhile; the location's foreign key fails
        return
    permissions = document_permissions(drive)
    if permissions is not None and _share(permissions, [document.pk]):
        _queue_index_update([document.pk])


def _queue_index_update(document_ids: list[int]) -> None:
    """The search index holds who may view a document."""
    from sources.tasks import update_index

    transaction.on_commit(lambda: update_index.delay(document_ids))


def documents_to_apply(
    drive_ids: Iterable[int],
    user: User | None,
) -> QuerySet[Document]:
    """Documents of the drives that ``user`` may change with :func:`apply`.

    Somebody who is no sources admin does not touch documents of other users,
    e.g. of a file that was moved here from another source.
    """
    documents = Document.objects.filter(
        root_document__isnull=True,
        pk__in=DocumentLocation.objects.filter(drive_id__in=list(drive_ids))
        .exclude(status=DocumentLocation.Status.DELETED)
        .values("document_id"),
    )
    if is_sources_admin(user):
        return documents
    return documents.filter(Q(owner__isnull=True) | Q(owner=user))


def _batches(ids: list[int]) -> Iterator[list[int]]:
    for start in range(0, len(ids), BATCH_SIZE):
        yield ids[start : start + BATCH_SIZE]


def apply(drive: SourceDrive, user: User) -> int:
    """Pass the permissions of ``drive`` on to its existing documents.

    Sets the owner where there is none and adds the permissions. Returns the
    number of documents.
    """
    permissions = document_permissions(drive)
    if permissions is None:
        return 0
    ids = list(
        documents_to_apply([drive.pk], user)
        .order_by("pk")
        .values_list("pk", flat=True),
    )
    for batch in _batches(ids):
        with transaction.atomic():
            if permissions.owner_id is not None:
                Document.objects.filter(pk__in=batch, owner__isnull=True).update(
                    owner_id=permissions.owner_id,
                    modified=timezone.now(),
                )
            _share(permissions, batch)
            _queue_index_update(batch)
    return len(ids)
