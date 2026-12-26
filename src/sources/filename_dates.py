"""Creation date from file names that start with ``YYYYMMDD`` (#212).

New files: :func:`date_of_new_file` is asked before anything else that upstream's
consumer takes the date from (metadata of the file, its text, its time stamp).

Existing documents are corrected on request only. :func:`plan` says for a
selection which dates would change and what that means for files in the sources,
:func:`start` carries it out. A date that somebody changed after the document was
added is left alone unless that is asked for.
"""

from __future__ import annotations

import datetime
import functools
import itertools
import posixpath
import re
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from documents.models import Document
from documents.models import PaperlessTask
from documents.models import Workflow
from documents.models import WorkflowTrigger
from sources import conf
from sources import fileops
from sources import sorting
from sources import targets
from sources.models import DocumentLocation
from sources.pathrules import RuleSet
from sources.targets import TargetError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator

    from django.contrib.auth.models import User

    from documents.plugins.date_parsing import DateParserPluginBase

_DATE = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})(?![0-9])")

#: Marks the entries of :func:`start` in the history of a document.
REASON = "Creation date from file name"

#: Any date that no document has: shows whether a file name contains the date.
_PROBE = datetime.date(1801, 2, 3)


def parse(name: str | None) -> datetime.date | None:
    """The date at the start of ``name``, by the rules of upstream's parser:
    after 1900, not in the future, and not one of the ignored dates."""
    match = _DATE.match(name or "")
    if match is None:
        return None
    try:
        date = datetime.date(*map(int, match.groups()))
    except ValueError:
        return None
    if (
        date.year <= 1900
        or date > timezone.localdate()
        or date in settings.IGNORE_DATES
    ):
        return None
    return date


def date_of_new_file(name: str | None) -> datetime.datetime | None:
    """For upstream's consumer, which works with the start of the day."""
    if not conf.date_from_filename():
        return None
    date = parse(name)
    if date is None:
        return None
    return timezone.make_aware(datetime.datetime.combine(date, datetime.time.min))


def suggested_dates(
    document: Document,
    parser: DateParserPluginBase,
) -> Iterator[datetime.datetime]:
    """Date suggestions: the one of the file name first."""
    location = None if document.filename else fileops.location_of(document)
    date = date_of_new_file(_name_of(document, location))
    # Indexed documents have no file name of their own
    name = document.filename or (location.file_name if location else "")
    return itertools.chain(
        [date] if date else [],
        parser.parse(name, document.content),
    )


def _name_of(document: Document, location: DocumentLocation | None) -> str:
    """The name that the owner gave the file.

    In a source that is its current one, unless a storage path put the creation
    date there: that would only confirm what Paperless believes already.
    """
    original = document.original_filename or ""
    if location is None:
        return original
    name = location.file_name
    if document.storage_path_id is None or parse(name) is None:
        return name
    stem = _wanted_name(document, document.created)
    if (
        stem is not None
        and _is_named(name, stem)
        and _wanted_name(document, _PROBE) != stem
    ):
        return original
    return name


def _is_named(name: str, stem: str) -> bool:
    current = posixpath.splitext(name)[0]
    return re.fullmatch(rf"{re.escape(stem)}( \(PPL-[0-9]+\))?", current) is not None


def _wanted_name(document: Document, created: datetime.date) -> str | None:
    wish = _wanted(document, created)
    return wish.segments[-1] if wish is not None and wish.segments else None


def _wanted(document: Document, created: datetime.date) -> targets.Wanted | None:
    """Where the file would belong with this creation date."""
    before = document.created
    document.created = created
    try:
        return targets.wanted(document)
    except TargetError:
        return None
    finally:
        document.created = before


# --------------------------------------------------------------------------
# Existing documents
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    """A creation date that would be corrected."""

    document: Document
    file_name: str
    old_date: datetime.date
    new_date: datetime.date
    #: Somebody changed the date after the document was added.
    changed_later: bool
    #: Where its file in a source moves because of it.
    new_path: str | None = None


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)
    #: Documents with another date that the user may not change.
    not_permitted: int = 0
    #: Documents that have the date of their file name already.
    correct: int = 0
    #: Documents whose file name does not start with a date.
    without_date: int = 0


def plan(document_ids: Iterable[int], *, changeable: Iterable[int]) -> Plan:
    """Which dates of ``document_ids`` differ from their file names.

    ``changeable``: those of them that the user may change.
    """
    result = Plan()
    changeable = set(changeable)
    documents = list(
        Document.objects.filter(pk__in=document_ids, root_document__isnull=True)
        .select_related("storage_path", "correspondent", "document_type", "owner")
        .prefetch_related("tags")
        .order_by("pk"),
    )
    locations = {
        location.document_id: location
        for location in DocumentLocation.objects.filter(
            document_id__in=[document.pk for document in documents],
            status=DocumentLocation.Status.PRESENT,
        ).select_related("drive__account")
    }
    found: list[tuple[Document, DocumentLocation | None, str, datetime.date]] = []
    for document in documents:
        location = None if document.filename else locations.get(document.pk)
        name = _name_of(document, location)
        date = parse(name)
        if date is None:
            result.without_date += 1
        elif date == document.created:
            result.correct += 1
        elif document.pk not in changeable:
            result.not_permitted += 1
        else:
            found.append((document, location, name, date))
    changed_later = _changed_later([document.pk for document, *_ in found])
    rules = functools.cache(RuleSet.from_drive)
    for document, location, name, date in found:
        result.changes.append(
            Change(
                document=document,
                file_name=name,
                old_date=document.created,
                new_date=date,
                changed_later=document.pk in changed_later,
                new_path=_new_path(document, location, date, rules),
            ),
        )
    return result


def _new_path(
    document: Document,
    location: DocumentLocation | None,
    date: datetime.date,
    rules: functools._lru_cache_wrapper[RuleSet],
) -> str | None:
    """Where the file in a source goes; ``None`` if it stays."""
    if document.storage_path is None or not conf.enabled():
        return None
    old, new = _wanted(document, document.created), _wanted(document, date)
    if new is None or not new.path or (old is not None and old.path == new.path):
        return None  # only a changed target moves a file (sources.fileops)
    before = document.created
    document.created = date
    try:
        target = sorting.target_of(document, location, rules)
    except TargetError:
        return None  # not allowed or not possible: only the date changes
    finally:
        document.created = before
    return target.display if target is not None else None


def history_known() -> bool:
    """Whether it is recorded that a date was changed."""
    return bool(settings.AUDIT_LOG_ENABLED)


def _changed_later(document_ids: list[int]) -> set[int]:
    """Documents whose date was last changed by anything but :func:`start`."""
    if not history_known():
        return set()
    from auditlog.models import LogEntry

    result: set[int] = set()
    entries = (
        LogEntry.objects.get_for_model(Document)
        .filter(
            object_id__in=document_ids,
            action=LogEntry.Action.UPDATE,
            changes__has_key="created",
        )
        .order_by("timestamp", "pk")
        .values_list("object_id", "changes", "additional_data")
    )
    for document_id, changes, data in entries:
        old, new = changes["created"]
        if str(old)[:10] == str(new)[:10]:
            continue  # the same day, once with and once without a time
        if (data or {}).get("reason") == REASON:
            result.discard(document_id)
        else:
            result.add(document_id)
    return result


def starts_workflows() -> bool:
    """Whether "Document Updated" workflows look at the changed documents."""
    return Workflow.objects.filter(
        enabled=True,
        triggers__type=WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
    ).exists()


def start(changes: Iterable[Change], *, user: User | None = None) -> int:
    """Set the dates of a :func:`plan`. Returns how many were changed.

    Everything that follows from it (search index, files, workflows) is up to
    upstream's task for changes of many documents.
    """
    from documents.tasks import bulk_update_documents

    changed: list[int] = []
    with transaction.atomic():
        for change in changes:
            # Not if the date was changed since the plan was made
            if Document.objects.filter(
                pk=change.document.pk,
                created=change.old_date,
            ).update(created=change.new_date):
                changed.append(change.document.pk)
                _log(change, user)
        if changed:
            transaction.on_commit(
                lambda: bulk_update_documents.apply_async(
                    kwargs={"document_ids": changed},
                    headers={"trigger_source": PaperlessTask.TriggerSource.SYSTEM},
                ),
            )
    return len(changed)


def _log(change: Change, user: User | None) -> None:
    """``update()`` does not write the history itself."""
    if not history_known():
        return
    from auditlog.models import LogEntry

    LogEntry.objects.log_create(
        instance=change.document,
        changes={"created": [str(change.old_date), str(change.new_date)]},
        action=LogEntry.Action.UPDATE,
        actor=user,
        additional_data={"reason": REASON},
    )
