"""When the rules of the storage paths are applied to a document (#214).

A document is *automatic* or *fixed* (:class:`~sources.models.StoragePathAssignment`):

* **Automatic:** after every change the rules (:mod:`sources.storage_rules`) are
  checked. With an inbox tag the result is only shown. If no rule applies, the
  document keeps its storage path.
* **Fixed:** somebody else set the storage path: a user, an app, or a workflow.

Who set it is found out by comparing: the row holds the storage path the rules
assigned. If the document has another one, it was not them. So every way to set a
storage path counts, and sending back an unchanged value does not. A workflow that
assigns the storage path the document has already says so (:func:`fix`).

How a change gets here: :mod:`sources.signals` reports changed documents to
:func:`document_changed`. They are collected in upstream's scope for file moves
(``documents.file_moves``), i.e. a request or a task, and looked at when it ends,
after its workflows. An assignment writes the document without signals: it starts
neither workflows nor another check.
"""

from __future__ import annotations

import functools
import logging
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from celery import current_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from documents.models import Document
from sources.models import StoragePathAssignment
from sources.models import StoragePathRule
from sources.storage_rules import Rules

if TYPE_CHECKING:
    from collections.abc import Iterable

    from documents.classifier import DocumentClassifier
    from documents.models import StoragePath

logger = logging.getLogger("paperless.sources.storage_assignment")

#: Marks assignments by a rule in the history of a document.
REASON = "Storage path rule"


# --------------------------------------------------------------------------
# State of a document
# --------------------------------------------------------------------------


def _write(
    document: Document,
    *,
    automatic: bool,
    assigned_by: str = "",
) -> StoragePathAssignment:
    row, _created = StoragePathAssignment.objects.update_or_create(
        document_id=document.pk,
        defaults={
            "automatic": automatic,
            "storage_path_id": document.storage_path_id,
            "assigned_by": assigned_by,
        },
    )
    return row


def _row(document: Document) -> StoragePathAssignment | None:
    return StoragePathAssignment.objects.filter(document_id=document.pk).first()


def _is_automatic(document: Document, row: StoragePathAssignment | None) -> bool:
    if row is None:
        return document.storage_path_id is None
    return row.automatic and row.storage_path_id == document.storage_path_id


def is_automatic(document: Document) -> bool:
    return _is_automatic(document, _row(document))


def _record(document: Document, row: StoragePathAssignment | None) -> bool:
    """Remember that somebody else set the storage path. Returns whether the
    document is automatic."""
    automatic = _is_automatic(document, row)
    if not automatic and (
        row is None or row.automatic or row.storage_path_id != document.storage_path_id
    ):
        _write(document, automatic=False)
    return automatic


def fix(document: Document) -> None:
    """Keep the storage path that the document has (or none)."""
    _write(document, automatic=False)


def set_automatic(document: Document) -> None:
    """Let the rules decide again. Does not check them yet."""
    if not is_automatic(document):
        _write(document, automatic=True)


def add_missing(
    documents: Any = None,
    assignments: Any = StoragePathAssignment,
) -> None:
    """Documents that have a storage path without a row keep it: it is not known
    who set it. The migration passes its own models."""
    manager = documents.objects if documents else Document.global_objects
    ids = (
        manager.filter(storage_path__isnull=False, root_document__isnull=True)
        .exclude(pk__in=assignments.objects.values("document"))
        .values_list("pk", "storage_path_id")
    )
    batch: list[Any] = []
    for document_id, storage_path_id in list(ids):
        batch.append(
            assignments(
                document_id=document_id,
                storage_path_id=storage_path_id,
                automatic=False,
            ),
        )
        if len(batch) == 1000:
            assignments.objects.bulk_create(batch)
            batch = []
    assignments.objects.bulk_create(batch)


def storage_path_removed(storage_path: StoragePath) -> None:
    """Its documents have none afterwards, which nobody chose."""
    StoragePathAssignment.objects.filter(
        document__storage_path_id=storage_path.pk,
    ).update(automatic=True, storage_path=None, assigned_by="")


# --- documents made from others (split, merge …) ----------------------------


def mode_to_copy(document: Document) -> bool | None:
    """For upstream's ``DocumentMetadataOverrides``: the storage path is copied to
    the new document, which must not count as "set by hand"."""
    row = _row(document)
    return _is_automatic(document, row) if row is not None else None


def apply_copied_mode(
    document: Document,
    automatic: bool | None,  # noqa: FBT001 - from upstream's consumer
) -> None:
    if automatic is not None:
        _write(document, automatic=automatic)


# --------------------------------------------------------------------------
# Checking the rules
# --------------------------------------------------------------------------


def waits_for_inbox(document: Document) -> bool:
    return document.tags.filter(is_inbox_tag=True).exists()


def _learned_before(
    document: Document,
    row: StoragePathAssignment | None,
) -> int | None:
    if row is None or row.assigned_by != StoragePathRule.Assignment.LEARNED:
        return None
    return document.storage_path_id


def document_changed(document_id: int) -> None:
    """Look at the document when the current request or task is finished."""
    from documents import file_moves
    from sources import tag_triggers

    if tag_triggers.is_importing():
        return
    if not file_moves.note_changed_document(document_id):
        file_moves.after_commit(lambda: check([document_id]))


class _ClassifierNeeded(Exception):
    pass


def _refuse_classifier() -> None:
    raise _ClassifierNeeded


def _load_classifier() -> DocumentClassifier | None:
    from documents.classifier import load_classifier

    return load_classifier()


def check(
    document_ids: Iterable[int],
    *,
    in_request: bool | None = None,
) -> list[int]:
    """Apply the rules to documents that have changed.

    Loading the classifier takes long, so a request leaves documents that need it
    to a task. Returns the documents that got another storage path.
    """
    ids = set(document_ids)
    if not ids:
        return []
    if in_request is None:
        in_request = not current_task
    try:
        return _check(ids, in_request=in_request)
    except Exception:
        # The change itself is saved, and the moves of its files are still to come
        logger.exception("Error checking the storage paths")
        return []


def _check(ids: set[int], *, in_request: bool) -> list[int]:
    ids |= set(
        Document.objects.filter(pk__in=ids, root_document__isnull=False).values_list(
            "root_document_id",
            flat=True,
        ),
    )
    documents = list(
        Document.objects.filter(pk__in=ids, root_document__isnull=True)
        .select_related("storage_path_assignment", "owner")
        .order_by("pk"),
    )
    rules = Rules()
    load = _refuse_classifier if in_request else functools.cache(_load_classifier)
    assigned: list[int] = []
    later: list[int] = []
    for document in documents:
        row = getattr(document, "storage_path_assignment", None)
        try:
            if not _record(document, row) or not rules or waits_for_inbox(document):
                continue
            rule = rules.decide(
                document,
                load,
                learned_before=_learned_before(document, row),
            )
            if rule is not None and _assign(document, rule):
                assigned.append(document.pk)
        except _ClassifierNeeded:
            later.append(document.pk)
        except Exception:
            # One broken rule or document must not affect the others.
            logger.exception(f"Error checking the storage path of {document.pk}")
    if later:
        from sources.tasks import assign_storage_paths

        assign_storage_paths.delay(later)
    if assigned:
        _publish(assigned)
    return assigned


def _assign(document: Document, rule: StoragePathRule) -> bool:
    """Returns whether the storage path is another one now."""
    old, new = document.storage_path_id, rule.storage_path_id
    with transaction.atomic():
        if old != new:
            # Not if somebody set it since the document was read
            if not Document.objects.filter(pk=document.pk, storage_path_id=old).update(
                storage_path_id=new,
                modified=timezone.now(),
            ):
                return False
            document.storage_path = rule.storage_path
            _log(document, old, new)
        _write(document, automatic=True, assigned_by=rule.assignment)
    if old == new:
        return False
    logger.info(f"Assigning storage path {rule.storage_path} to {document}")
    return True


def _log(document: Document, old: int | None, new: int) -> None:
    """``update()`` does not write the history itself."""
    if not settings.AUDIT_LOG_ENABLED:
        return
    from auditlog.models import LogEntry

    LogEntry.objects.log_create(
        instance=document,
        changes={"storage_path": [str(old), str(new)]},
        action=LogEntry.Action.UPDATE,
        additional_data={"reason": REASON},
    )


def _publish(document_ids: list[int]) -> None:
    from documents.file_moves import move_files_for_document
    from sources.tag_triggers import publish

    for document_id in document_ids:
        try:
            move_files_for_document(document_id)
        except Exception:
            logger.exception(f"Error moving the files of document {document_id}")
    publish(document_ids)


# --------------------------------------------------------------------------
# Upstream's own assignment: adding a document, and document_retagger
# --------------------------------------------------------------------------


def assign_now(
    document: Document,
    *,
    classifier: DocumentClassifier | None,
    replace: bool,
    dry_run: bool,
    logging_group: object = None,
) -> StoragePath | None:
    """For upstream's ``set_storage_path``, which has a classifier already.

    Fixed documents and those with an inbox tag are left alone.
    """
    if document.root_document_id is not None or (document.storage_path and not replace):
        return None
    row = _row(document)
    if not _is_automatic(document, row) or waits_for_inbox(document):
        return None
    rule = Rules().decide(
        document,
        lambda: classifier,
        learned_before=_learned_before(document, row),
    )
    if rule is None:
        return None
    if not dry_run:
        if rule.storage_path_id != document.storage_path_id:
            logger.info(
                f"Assigning storage path {rule.storage_path} to {document}",
                extra={"group": logging_group},
            )
            document.storage_path = rule.storage_path
            document.save(update_fields=("storage_path",))
        _write(document, automatic=True, assigned_by=rule.assignment)
    return rule.storage_path


# --------------------------------------------------------------------------
# On request: preview, set back to automatic, check again
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Preview:
    """The state of a document, and what the rules say about it."""

    automatic: bool
    waiting: bool
    storage_path: StoragePath | None
    #: The kind of rule that assigned the current storage path.
    assigned_by: str
    #: What the rules would assign now; ``None`` if none applies, or for a
    #: fixed document.
    rule: StoragePathRule | None


def preview(document: Document) -> Preview:
    row = _row(document)
    automatic = _is_automatic(document, row)
    rule = (
        Rules().decide(
            document,
            _load_classifier,
            learned_before=_learned_before(document, row),
        )
        if automatic
        else None
    )
    return Preview(
        automatic=automatic,
        waiting=waits_for_inbox(document),
        storage_path=document.storage_path,
        assigned_by=row.assigned_by if row and automatic else "",
        rule=rule,
    )


@dataclass(frozen=True)
class Change:
    """A document that would get another storage path."""

    document: Document
    rule: StoragePathRule
    #: It has an inbox tag: assigned when that is removed.
    waiting: bool


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)
    #: Fixed documents that would become automatic, whatever they get.
    set_automatic: list[int] = field(default_factory=list)
    #: Fixed documents, if they are to stay fixed.
    fixed: int = 0
    unchanged: int = 0
    not_permitted: int = 0


def plan(
    document_ids: Iterable[int],
    *,
    changeable: Iterable[int],
    include_fixed: bool,
) -> Plan:
    """What checking these documents would do.

    ``include_fixed`` sets fixed ones back to automatic. ``changeable``: those
    that the user may change.
    """
    result = Plan()
    changeable = set(changeable)
    rules = Rules()
    load = functools.cache(_load_classifier)
    documents = (
        Document.objects.filter(pk__in=document_ids, root_document__isnull=True)
        .select_related("storage_path_assignment", "storage_path", "owner")
        .order_by("pk")
    )
    for document in documents:
        row = getattr(document, "storage_path_assignment", None)
        automatic = _is_automatic(document, row)
        if not automatic and not include_fixed:
            result.fixed += 1
            continue
        if document.pk not in changeable:
            result.not_permitted += 1
            continue
        if not automatic:
            result.set_automatic.append(document.pk)
        rule = rules.decide(
            document,
            load,
            learned_before=_learned_before(document, row) if automatic else None,
        )
        if rule is None or rule.storage_path_id == document.storage_path_id:
            result.unchanged += 1
            continue
        result.changes.append(Change(document, rule, waits_for_inbox(document)))
    return result


def start(plan: Plan) -> int:
    """Carry out a :func:`plan`, in a task. Returns how many documents it is for."""
    from sources.tasks import assign_storage_paths

    with transaction.atomic():
        for document in Document.objects.filter(pk__in=plan.set_automatic):
            set_automatic(document)
        ids = sorted(
            {change.document.pk for change in plan.changes} | set(plan.set_automatic),
        )
        if ids:
            transaction.on_commit(lambda: assign_storage_paths.delay(ids))
    return len(ids)
