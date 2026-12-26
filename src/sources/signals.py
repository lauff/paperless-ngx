"""Signal handlers of the sources app. Connected in ``SourcesConfig.ready``."""

from __future__ import annotations

import logging
from typing import Any

from billiard.exceptions import TimeLimitExceeded
from billiard.exceptions import WorkerLostError
from celery.signals import task_failure
from celery.signals import task_postrun
from celery.signals import worker_init
from django.core.signals import request_finished
from django.db import connection
from django.db.models.signals import m2m_changed
from django.db.models.signals import post_delete
from django.db.models.signals import post_save
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django_softdelete.signals import post_restore
from django_softdelete.signals import post_soft_delete

from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import StoragePath
from documents.signals import document_consumption_finished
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


@receiver(
    post_soft_delete,
    sender="documents.Document",
    dispatch_uid="sources_file_of_deleted_document",
)
def file_of_deleted_document(sender: Any, instance: Any, **kwargs: Any) -> None:
    """The document went to the trash: so does its file, if the mode of the source
    allows it and a user deleted the document (#194)."""
    from sources import deletion

    deletion.document_deleted(instance)


@receiver(
    post_restore,
    sender="documents.Document",
    dispatch_uid="sources_file_of_restored_document",
)
def file_of_restored_document(sender: Any, instance: Any, **kwargs: Any) -> None:
    from sources import deletion
    from sources import ignoring

    deletion.document_restored(instance)
    ignoring.document_restored(instance)


@receiver(
    pre_delete,
    sender="documents.Document",
    dispatch_uid="sources_file_of_purged_document",
)
def file_of_purged_document(sender: Any, instance: Any, **kwargs: Any) -> None:
    """The trash is emptied (see above for ``origin``)."""
    if "origin" in kwargs:
        from sources import deletion

        deletion.document_purged(instance.pk)


@receiver(task_postrun, dispatch_uid="sources_release_leases_task")
@receiver(request_finished, dispatch_uid="sources_release_leases_request")
def release_leased_originals(sender: Any, **kwargs: Any) -> None:
    """Remove local copies of external originals leased by the finished task
    or request (see ``sources.access.local_original``)."""
    from sources.access import release_leases

    release_leases()


@receiver(
    pre_delete,
    sender="sources.SourceDrive",
    dispatch_uid="sources_storage_paths_drive_deleted",
)
def keep_name_of_removed_drive(sender: Any, instance: Any, **kwargs: Any) -> None:
    """Storage paths with this source as storage location still show its name."""
    from sources.models import StoragePathTarget

    StoragePathTarget.objects.filter(drive_id=instance.pk).update(
        removed_drive_name=instance.name,
    )


# --- file operations (#45-#48, #191) ---------------------------------------
#
# Changes of a document are reported by upstream's file mover
# (``documents.file_moves``), which sees everything that affects a file name.


@receiver(document_consumption_finished, dispatch_uid="sources_register_upload")
def register_upload(sender: Any, document: Any, **kwargs: Any) -> None:
    """A new upload may belong into a source (#45)."""
    if not conf.enabled():
        return
    from sources import fileops

    fileops.register_upload(document)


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


# --- workflow triggers "Tag Assigned" and "Tag Removed" (#207) ---------------


@receiver(
    m2m_changed,
    sender=Document.tags.through,
    dispatch_uid="sources_tags_changed",
)
def tags_changed(
    sender: Any,
    instance: Any,
    action: str,
    reverse: bool,  # noqa: FBT001 - Django's signature
    pk_set: set[int] | None,
    **kwargs: Any,
) -> None:
    from sources import tag_triggers

    tag_triggers.tags_changed(instance, action, reverse=reverse, pk_set=pk_set)
    if action in ("post_add", "post_remove"):
        for document_id in pk_set or () if reverse else (instance.pk,):
            _check_storage_path(document_id)
    elif action == "post_clear" and not reverse:
        _check_storage_path(instance.pk)


@receiver(
    post_save,
    sender="documents.WorkflowRun",
    dispatch_uid="sources_workflow_ran",
)
def workflow_ran(
    sender: Any,
    instance: Any,
    *,
    created: bool,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    if created and not raw:
        from sources import tag_triggers

        tag_triggers.workflow_ran(instance.document_id, instance.workflow_id)


def _pending_token(task: Any, args: Any, kwargs: Any) -> str:
    """Backlog token of a ``consume_file`` call, or ``""``."""
    if getattr(task, "name", "") != "documents.tasks.consume_file":
        return ""
    input_doc = (args or [None])[0] if args else (kwargs or {}).get("input_doc")
    location = getattr(input_doc, "source_location", None)
    if not isinstance(location, dict):
        return ""
    return str(location.get("pending") or "")


@receiver(task_postrun, dispatch_uid="sources_backlog_consumed")
def backlog_consumption_finished(
    sender: Any = None,
    task: Any = None,
    args: Any = None,
    kwargs: Any = None,
    retval: Any = None,
    state: str | None = None,
    **extra: Any,
) -> None:
    """A backlog file's consumption ended (#35).

    If the consumer stored the location, the row is already done; otherwise
    this was a failed attempt. Either way a slot is free: feed the backlog.
    """
    token = _pending_token(task or sender, args, kwargs)
    if not token:
        return
    from sources import backlog

    error = str(retval) if state != "SUCCESS" or retval else ""
    try:
        backlog.finished(token, error=error)
    except Exception:  # pragma: no cover - never break the worker
        logger.exception("Could not record the end of a backlog consumption")
    if state == "SUCCESS":
        from sources import fileops
        from sources import moves

        try:
            moves.consumption_finished(token)
            fileops.indexing_finished(token)
        except Exception:  # pragma: no cover - never break the worker
            logger.exception("Could not finish the indexing of a file")
    if conf.enabled() and backlog.has_work():
        from sources.tasks import feed_backlog

        feed_backlog.delay()


@receiver(task_failure, dispatch_uid="sources_backlog_process_lost")
def backlog_process_lost(
    sender: Any = None,
    exception: BaseException | None = None,
    args: Any = None,
    kwargs: Any = None,
    **extra: Any,
) -> None:
    """The process of a consumption was killed (time limit, out of memory).

    ``task_postrun`` never runs then; Celery reports the loss from the
    worker's main process instead (#176).
    """
    if isinstance(exception, TimeLimitExceeded | WorkerLostError):
        try:
            backlog_consumption_finished(
                task=sender,
                args=args,
                kwargs=kwargs,
                retval=f"{type(exception).__name__}: {exception}",
                state="FAILURE",
            )
        finally:
            _close_main_process_connection()


@receiver(worker_init, dispatch_uid="sources_backlog_worker_init")
def release_interrupted_consumptions(sender: Any = None, **kwargs: Any) -> None:
    """A Celery worker starts: continue the backlog right away (#176) and close
    the task list entries of interrupted tasks (#185).

    ``worker_init`` is sent before the worker takes its first task.
    """
    if not conf.enabled():
        return
    from sources import backlog
    from sources import fileops
    from sources import interrupted_tasks
    from sources import splitting
    from sources.tasks import feed_backlog
    from sources.tasks import process_file_operations
    from sources.tasks import split_documents

    try:
        if splitting.in_the_way():
            split_documents.delay()
        released = backlog.release_interrupted(
            str(getattr(sender, "hostname", "") or ""),
        )
        if released:
            logger.info("Queued %s interrupted file(s) again", released)
        if backlog.has_work():
            feed_backlog.delay()
    except Exception:  # never keep the worker from starting
        logger.exception("Could not resume the backlog")
    try:
        closed = interrupted_tasks.close_started()
        if closed:
            logger.info("Marked %s interrupted task(s) as revoked", closed)
    except Exception:
        logger.exception("Could not close interrupted tasks")
    try:
        if fileops.has_work():
            process_file_operations.delay()
    except Exception:
        logger.exception("Could not continue the file operations")
    finally:
        _close_main_process_connection()


def _close_main_process_connection() -> None:
    """The main process forks the pool processes: don't hand them a connection."""
    connection.close()


@receiver(
    post_delete,
    sender="sources.SourceAccount",
    dispatch_uid="sources_account_grants_deleted",
)
@receiver(
    post_delete,
    sender="sources.SourceDrive",
    dispatch_uid="sources_drive_grants_deleted",
)
def forget_permissions(sender: Any, instance: Any, **kwargs: Any) -> None:
    """Object permissions refer to a source only by its ID (#179)."""
    from sources.ownership import remove_grants

    remove_grants(instance)


# --- rules of the storage paths (#214) ---------------------------------------


@receiver(post_save, sender=StoragePath, dispatch_uid="sources_storage_path_saved")
def storage_path_saved(
    sender: Any,
    instance: Any,
    *,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    """Upstream's matching fields may have been changed (form, app, script)."""
    if not raw:
        from sources import storage_rules

        storage_rules.columns_written(instance)


@receiver(pre_delete, sender=StoragePath, dispatch_uid="sources_storage_path_deleted")
def storage_path_deleted(sender: Any, instance: Any, **kwargs: Any) -> None:
    from sources import storage_assignment

    storage_assignment.storage_path_removed(instance)


@receiver(post_save, sender=Document, dispatch_uid="sources_check_document")
def document_saved(
    sender: Any,
    instance: Any,
    *,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    if not raw:
        _check_storage_path(instance.pk)


@receiver(
    post_save,
    sender=CustomFieldInstance,
    dispatch_uid="sources_check_custom_field_saved",
)
@receiver(
    post_delete,
    sender=CustomFieldInstance,
    dispatch_uid="sources_check_custom_field_deleted",
)
@receiver(
    post_soft_delete,
    sender=CustomFieldInstance,
    dispatch_uid="sources_check_custom_field_removed",
)
def custom_field_changed(
    sender: Any,
    instance: Any,
    *,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    if not raw:
        _check_storage_path(instance.document_id)


def _check_storage_path(document_id: int) -> None:
    from sources import storage_assignment

    storage_assignment.document_changed(document_id)
