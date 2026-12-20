"""Signal handlers of the sources app. Connected in ``SourcesConfig.ready``."""

from __future__ import annotations

import logging
from typing import Any

from celery.signals import task_postrun
from django.core.signals import request_finished
from django.db.models.signals import post_delete
from django.db.models.signals import post_save
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from sources import conf

logger = logging.getLogger("paperless.sources.signals")


@receiver(
    pre_delete,
    sender="documents.Document",
    dispatch_uid="sources_ignore_deleted",
)
def ignore_files_of_deleted_document(sender: Any, instance: Any, **kwargs: Any) -> None:
    """A permanently deleted document must not come back with the next sync (#50).

    Moving a document to the trash is a soft delete: its locations stay (soft
    deleted) and the sync leaves them alone, so the trash can be undone. Only
    a real delete (emptying the trash) records the files that were still
    present as ignored. Django's collector passes ``origin`` for real deletes;
    django-soft-delete sends ``pre_delete`` without it. Never touches a file.
    """
    if "origin" not in kwargs or not conf.ignore_deleted():
        return
    from sources.models import DocumentLocation
    from sources.models import IgnoredItem

    locations = (
        DocumentLocation.global_objects.filter(
            document_id=instance.pk,
            status=DocumentLocation.Status.PRESENT,
        )
        .exclude(external_id="")
        .values_list("drive_id", "external_id", "path")
    )
    for drive_id, external_id, path in locations:
        _, created = IgnoredItem.objects.get_or_create(
            drive_id=drive_id,
            external_id=external_id,
            defaults={"path": path, "reason": IgnoredItem.Reason.DELETED},
        )
        if created:
            logger.info(f"Ignoring {path} from now on: its document was deleted")


@receiver(task_postrun, dispatch_uid="sources_release_leases_task")
@receiver(request_finished, dispatch_uid="sources_release_leases_request")
def release_leased_originals(sender: Any, **kwargs: Any) -> None:
    """Remove local copies of external originals leased by the finished task
    or request (see ``sources.access.local_original``)."""
    from sources.access import release_leases

    release_leases()


@receiver(post_save, sender="sources.SourceDrive", dispatch_uid="sources_roots_saved")
@receiver(
    post_delete,
    sender="sources.SourceDrive",
    dispatch_uid="sources_roots_deleted",
)
def forget_protected_roots(sender: Any, **kwargs: Any) -> None:
    """Drives changed: re-read the protected source folders (#52)."""
    from sources.protection import invalidate_roots

    invalidate_roots()
