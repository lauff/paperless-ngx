"""Workflow triggers "Tag Assigned" and "Tag Removed" (#207).

Upstream's triggers only see that a document *has* a tag. These two start a
workflow when a tag was really assigned or removed. See ``_fork/WORKFLOWS.md``.

How a change gets here:

* ``Document.tags`` reports changes with ``m2m_changed`` (connected in
  :mod:`sources.signals`). Code that writes the relation table directly calls
  :func:`record_added` or :func:`record_removal`.
* Functions that change documents carry :func:`collects_tag_changes`: editing a
  document, bulk edits, the consumer and ``run_workflows``. The outermost one
  collects the changes and starts the workflows after its own writes are
  committed, so that neither side overwrites the other.
* A change outside of these functions (Django admin, scripts) starts the
  workflows in a task.

The changes are kept in *steps*: what the user did is one step, what each
workflow did is another. Adding and removing a tag within a step is no change.

Workflows started here may change tags as well, which can start more workflows.
Per document, each workflow runs at most once for one original change, so this
always ends.

The trigger types are only added to the choices of the serializer; the model,
and with it upstream's migrations, stay unchanged. The tags of a trigger are in
:class:`sources.models.TagTrigger`.
"""

from __future__ import annotations

import functools
import logging
from collections import defaultdict
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any
from typing import Final
from typing import ParamSpec
from typing import TypeVar

from django.db import transaction
from django.utils.translation import gettext_lazy as _

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Iterator

    from django.db.models import QuerySet
    from rest_framework import serializers

    from documents.models import Document
    from documents.models import Workflow
    from documents.models import WorkflowTrigger

logger = logging.getLogger("paperless.sources.tag_triggers")

P = ParamSpec("P")
R = TypeVar("R")

#: Trigger types of the fork. Far above upstream's, so they never collide.
TAG_ASSIGNED: Final[int] = 1001
TAG_REMOVED: Final[int] = 1002
TAG_TRIGGER_TYPES: Final[tuple[int, ...]] = (TAG_ASSIGNED, TAG_REMOVED)

TRIGGER_TYPE_CHOICES = [
    (TAG_ASSIGNED, _("Tag Assigned")),
    (TAG_REMOVED, _("Tag Removed")),
]


def add_trigger_types(field: serializers.ChoiceField) -> None:
    """Accept the fork's types in the ``type`` of a workflow trigger."""
    known = set(field.choices)
    field.choices = [
        *field.choices.items(),
        *(
            (value, label)
            for value, label in TRIGGER_TYPE_CHOICES
            if value not in known
        ),
    ]


# --------------------------------------------------------------------------
# Collecting
# --------------------------------------------------------------------------


@dataclass
class TagChange:
    """Tags a document got and lost in one step."""

    document_id: int
    assigned: set[int] = field(default_factory=set)
    removed: set[int] = field(default_factory=set)


class _Step:
    """The events of one step, reduced to what is different at its end."""

    def __init__(self) -> None:
        # (document, tag) -> [first event, last event], True = added
        self._events: dict[tuple[int, int], list[bool]] = {}

    def record(self, document_id: int, tag_id: int, *, added: bool) -> None:
        events = self._events.setdefault((document_id, tag_id), [added, added])
        events[1] = added

    def changes(self) -> list[TagChange]:
        changes: dict[int, TagChange] = {}
        for (document_id, tag_id), (first, last) in self._events.items():
            if first != last:  # back to where it was
                continue
            change = changes.setdefault(document_id, TagChange(document_id))
            (change.assigned if last else change.removed).add(tag_id)
        return list(changes.values())


class _Collector:
    def __init__(self, ran: Iterable[tuple[int, int]] = ()) -> None:
        #: (document, workflow) that already ran for this change
        self.ran: set[tuple[int, int]] = set(ran)
        self._changes: list[TagChange] = []
        self._step = _Step()

    def record(self, document_id: int, tag_id: int, *, added: bool) -> None:
        self._step.record(document_id, tag_id, added=added)

    def next_step(self) -> None:
        self._changes += self._step.changes()
        self._step = _Step()

    def take(self) -> list[TagChange]:
        self.next_step()
        changes, self._changes = self._changes, []
        return changes


_collector: ContextVar[_Collector | None] = ContextVar(
    "sources_tag_changes",
    default=None,
)
_ignored: ContextVar[bool] = ContextVar("sources_tag_changes_ignored", default=False)


@contextmanager
def _collecting(collector: _Collector) -> Iterator[None]:
    token = _collector.set(collector)
    try:
        yield
    finally:
        _collector.reset(token)


@contextmanager
def tag_change_scope(
    document_id: int | None = None,
    workflow_ids: Iterable[int] = (),
) -> Iterator[None]:
    """Collect tag changes and start the workflows at the end.

    ``workflow_ids`` already ran for the document (see :func:`chain_arguments`).
    An error discards the changes, because it usually undoes them as well.
    """
    current = _collector.get()
    if current is not None:
        current.next_step()
        yield
        current.next_step()
        return
    collector = _Collector(
        (document_id, pk) for pk in workflow_ids if document_id is not None
    )
    with _collecting(collector):
        yield
    changes = collector.take()
    if changes:
        _after_commit(lambda: run_tag_workflows(changes, collector.ran))


def collects_tag_changes(function: Callable[P, R]) -> Callable[P, R]:
    """:func:`tag_change_scope` for upstream functions."""

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with tag_change_scope():
            return function(*args, **kwargs)

    return wrapper


def ignores_tag_changes(function: Callable[P, R]) -> Callable[P, R]:
    """For the importer: it restores tags, nobody assigns them."""

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _ignored.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            _ignored.reset(token)

    return wrapper


def is_importing() -> bool:
    return _ignored.get()


def _after_commit(function: Callable[[], Any]) -> None:
    from documents.file_moves import in_user_transaction

    if in_user_transaction():
        transaction.on_commit(function)
    else:
        function()


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


def _record(pairs: Iterable[tuple[int, int]], *, added: bool) -> None:
    if _ignored.get():
        return
    collector = _collector.get()
    if collector is not None:
        for document_id, tag_id in pairs:
            collector.record(document_id, tag_id, added=added)
        return

    watched = _watched_tag_ids(TAG_ASSIGNED if added else TAG_REMOVED)
    tags_by_document: dict[int, list[int]] = defaultdict(list)
    for document_id, tag_id in pairs:
        if tag_id in watched:
            tags_by_document[document_id].append(tag_id)
    if not tags_by_document:
        return

    from sources.tasks import start_tag_workflows

    changes = [
        [document_id, tag_ids if added else [], [] if added else tag_ids]
        for document_id, tag_ids in tags_by_document.items()
    ]
    _after_commit(lambda: start_tag_workflows.delay(changes))


def record_added(rows: Iterable[Any]) -> None:
    """Rows of ``Document.tags.through`` that were created directly."""
    _record([(row.document_id, row.tag_id) for row in rows], added=True)


def record_removal(rows: QuerySet[Any]) -> None:
    """Call before rows of ``Document.tags.through`` are deleted directly."""
    if not _ignored.get():
        _record(rows.values_list("document_id", "tag_id"), added=False)


def tags_changed(
    instance: Any,
    action: str,
    *,
    reverse: bool,
    pk_set: set[int] | None,
) -> None:
    """``m2m_changed`` of ``Document.tags``."""
    if _ignored.get():
        return
    if action == "post_add":
        _record(
            [
                (pk, instance.pk) if reverse else (instance.pk, pk)
                for pk in pk_set or ()
            ],
            added=True,
        )
    elif action in ("pre_remove", "pre_clear"):
        # Before the change, because Django also reports tags that the document
        # does not have, and no tags at all for "clear".
        from documents.models import Document

        own, other = ("tag_id", "document_id") if reverse else ("document_id", "tag_id")
        rows = Document.tags.through.objects.filter(**{own: instance.pk})
        if action == "pre_remove":
            rows = rows.filter(**{f"{other}__in": pk_set or ()})
        record_removal(rows)


def workflow_ran(document_id: int | None, workflow_id: int) -> None:
    """A ``WorkflowRun`` was stored: the next workflow is another step."""
    collector = _collector.get()
    if collector is not None and document_id is not None:
        collector.ran.add((document_id, workflow_id))
        collector.next_step()


def chain_arguments(document: Document, workflow: Workflow) -> dict[str, list[int]]:
    """For a task that continues ``workflow``: the workflows that already ran.

    Empty as long as nobody uses the triggers of this module.
    """
    collector = _collector.get()
    if collector is None or not _tag_triggers().exists():
        return {}
    ran = {pk for document_id, pk in collector.ran if document_id == document.pk}
    return {"workflow_chain": sorted(ran | {workflow.pk})}


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

#: Triggers whose tags are part of the change that is being handled.
_active_triggers: ContextVar[frozenset[int]] = ContextVar(
    "sources_active_tag_triggers",
    default=frozenset(),
)


def tag_trigger_matches(
    document: Document,
    trigger: WorkflowTrigger,
) -> tuple[bool, str | None]:
    """Whether the current change starts ``trigger``, filters included."""
    from documents.matching import existing_document_matches_workflow

    if trigger.pk not in _active_triggers.get():
        return False, "None of the tags of the trigger was changed"
    return existing_document_matches_workflow(document, trigger)


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------


def _tag_triggers() -> QuerySet[Any]:
    from sources.models import TagTrigger

    return TagTrigger.objects.filter(
        trigger__type__in=TAG_TRIGGER_TYPES,
        trigger__workflows__enabled=True,
    )


def _watched_tag_ids(trigger_type: int) -> set[int]:
    return set(
        _tag_triggers()
        .filter(trigger__type=trigger_type, tags__isnull=False)
        .values_list("tags", flat=True),
    )


@dataclass
class _Candidate:
    """An enabled workflow and the tags its triggers wait for."""

    workflow_id: int
    # trigger type -> trigger -> tags
    triggers: dict[int, dict[int, set[int]]]

    def started_by(self, change: TagChange) -> Iterator[tuple[int, frozenset[int]]]:
        for trigger_type, changed in (
            (TAG_ASSIGNED, change.assigned),
            (TAG_REMOVED, change.removed),
        ):
            active = frozenset(
                trigger_id
                for trigger_id, tag_ids in self.triggers.get(trigger_type, {}).items()
                if tag_ids & changed
            )
            if active:
                yield trigger_type, active


def _candidates() -> list[_Candidate]:
    """In the order in which they run."""
    candidates: dict[int, _Candidate] = {}
    for workflow_id, trigger_type, trigger_id, tag_id in (
        _tag_triggers()
        .filter(tags__isnull=False)
        .order_by("trigger__workflows__order", "trigger__workflows")
        .values_list("trigger__workflows", "trigger__type", "trigger", "tags")
    ):
        candidate = candidates.setdefault(workflow_id, _Candidate(workflow_id, {}))
        candidate.triggers.setdefault(trigger_type, {}).setdefault(
            trigger_id,
            set(),
        ).add(tag_id)
    return list(candidates.values())


def run_tag_workflows(
    changes: Iterable[TagChange],
    ran: Iterable[tuple[int, int]] = (),
) -> None:
    """Run the workflows these changes start, and those that these start."""
    from documents.file_moves import defer_file_moves
    from documents.file_moves import flush_pending_file_moves

    candidates = _candidates()
    if not candidates:
        return
    collector = _Collector(ran)
    queue = deque(changes)
    affected: dict[int, None] = {}
    with _collecting(collector), defer_file_moves():
        while queue:
            change = queue.popleft()
            for candidate in candidates:
                if _run(candidate, change, collector):
                    affected[change.document_id] = None
            queue.extend(collector.take())
            # Per document, so that a long bulk edit makes steady progress
            flush_pending_file_moves()
    if affected:
        publish(list(affected))


def _run(candidate: _Candidate, change: TagChange, collector: _Collector) -> bool:
    """Whether the workflow ran for the document."""
    from documents.models import Document
    from documents.models import Workflow
    from documents.signals.handlers import run_workflows

    key = (change.document_id, candidate.workflow_id)
    for trigger_type, active in candidate.started_by(change):
        if key in collector.ran:
            return False
        document = Document.objects.filter(pk=change.document_id).first()
        workflow = Workflow.objects.filter(pk=candidate.workflow_id).first()
        if document is None or workflow is None:
            return False
        token = _active_triggers.set(active)
        try:
            run_workflows(
                trigger_type=trigger_type,
                document=document,
                workflow_to_run=workflow,
            )
        except Exception:
            # The change itself is stored; the other workflows still run.
            logger.exception(
                f"Error running {workflow} after a tag change of document {document.pk}",
            )
        finally:
            _active_triggers.reset(token)
        if key in collector.ran:
            return True
    return False


def publish(document_ids: list[int]) -> None:
    """Index the documents and tell open browser windows about them."""
    from documents.caching import clear_document_caches
    from documents.models import Document
    from documents.search import get_backend
    from documents.signals.handlers import add_or_update_document_in_llm_index
    from documents.signals.handlers import send_websocket_document_updated

    documents = Document.objects.in_bulk(document_ids)
    for document in documents.values():
        clear_document_caches(document.pk)
        send_websocket_document_updated(sender=None, document=document)
        add_or_update_document_in_llm_index(sender=None, document=document)
    with get_backend().batch_update() as batch:
        batch.add_or_update_ids(list(documents))
        for document_id in document_ids:
            if document_id not in documents:  # moved to the trash by a workflow
                batch.remove(document_id)
