"""Service functions that create or change sources consistently."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from typing import TypedDict

from django.db import transaction

from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PhotoCheckExemption
from sources.models import SourceDrive
from sources.models import SyncState

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sources.models import SourceAccount


class RuleSpec(TypedDict, total=False):
    kind: str
    expression: str
    comment: str


_OFFICE = "doc,docx,xls,xlsx,ppt,pptx,odt,ods,odp,rtf,txt,md,eml,msg,html,htm,xml"

#: Suggested rules for a new source (copied, then editable per source).
#: Scans are often stored as images, so images in included folders are indexed.
DEFAULT_PATH_RULES: tuple[RuleSpec, ...] = (
    {"kind": PathRule.Kind.INCLUDE, "expression": "*.pdf", "comment": "PDF"},
    {
        "kind": PathRule.Kind.INCLUDE,
        "expression": "*.{jpg,jpeg,png,tif,tiff,gif,webp,bmp}",
        "comment": "Images (scans)",
    },
    {
        "kind": PathRule.Kind.INCLUDE,
        "expression": f"*.{{{_OFFICE}}}",
        "comment": "Office and text documents",
    },
    {"kind": PathRule.Kind.EXCLUDE, "expression": "Camera Roll/", "comment": "Photos"},
    {"kind": PathRule.Kind.EXCLUDE, "expression": "Pictures/", "comment": "Photos"},
    {"kind": PathRule.Kind.EXCLUDE, "expression": "Bilder/", "comment": "Photos"},
    {
        "kind": PathRule.Kind.EXCLUDE,
        "expression": "Eigene Aufnahmen/",
        "comment": "Photos",
    },
    {"kind": PathRule.Kind.EXCLUDE, "expression": "Videos/", "comment": "Videos"},
    {
        "kind": PathRule.Kind.EXCLUDE,
        "expression": "**/*.{mp4,mov,avi,mkv,heic,heif,raw,cr2,nef,dng}",
        "comment": "Video and camera formats",
    },
    {
        "kind": PathRule.Kind.EXCLUDE,
        "expression": "**/~$*",
        "comment": "Office lock files",
    },
    {"kind": PathRule.Kind.EXCLUDE, "expression": "**/.*", "comment": "Hidden files"},
)


def replace_rules(drive: SourceDrive, rules: Iterable[RuleSpec]) -> list[PathRule]:
    """Replace all path rules of ``drive`` with ``rules`` (in order)."""
    created: list[PathRule] = []
    with transaction.atomic():
        drive.path_rules.all().delete()
        for position, spec in enumerate(rules):
            created.append(add_rule(drive, position=position, **spec))
    return created


def add_rule(
    drive: SourceDrive,
    *,
    kind: str,
    expression: str,
    comment: str = "",
    position: int | None = None,
) -> PathRule:
    """Add a rule. The expression is stored as typed and in normalized form."""
    if kind not in PathRule.Kind.values:
        msg = f"Unknown rule kind {kind!r}"
        raise ValueError(msg)
    if position is None:
        last = drive.path_rules.order_by("-position").first()
        position = 0 if last is None else last.position + 1
    normalized = normalize_expression(drive, expression)
    return PathRule.objects.create(
        drive=drive,
        kind=kind,
        expression=normalized,
        original=expression,
        comment=comment,
        position=position,
    )


def normalize_expression(drive: SourceDrive, expression: str) -> str:
    """Normalize a rule expression for ``drive`` (see ``sources.pathrules``).

    Raises ``pathrules.InvalidRule`` (a ``ValueError``) on invalid input, so
    bad rules are rejected on save, not at sync time.
    """
    from sources.pathrules import normalize

    return normalize(drive, expression)


def create_drive(
    account: SourceAccount,
    *,
    rules: Iterable[RuleSpec] | None = None,
    **fields: Any,
) -> SourceDrive:
    """Create a drive with its sync state and path rules in one transaction.

    ``rules=None`` copies :data:`DEFAULT_PATH_RULES`; pass ``[]`` for no rules
    (= everything included).
    """
    with transaction.atomic():
        drive = SourceDrive.objects.create(account=account, **fields)
        SyncState.objects.create(drive=drive)
        replace_rules(drive, DEFAULT_PATH_RULES if rules is None else rules)
    return drive


def queue_sync(drive: SourceDrive) -> str | None:
    """Queue a sync of ``drive``; returns the Celery task ID.

    Returns ``None`` (nothing queued) when sources are disabled or the drive
    is inactive. The task is sent after the current transaction commits.
    """
    from sources import conf

    if not conf.enabled() or not drive.active:
        return None
    from celery import uuid as celery_uuid

    from sources.tasks import sync_drive

    task_id = celery_uuid()
    transaction.on_commit(
        lambda: sync_drive.apply_async(args=(drive.pk,), task_id=task_id),
    )
    return task_id


def reinclude(item: IgnoredItem) -> None:
    """Remove ``item`` from the ignore list.

    An image is exempted from the photo heuristic (#36), whatever it was ignored
    for: the user wants it, so the next sync must not ignore it again.
    """
    from sources.photos import is_image

    if item.reason == IgnoredItem.Reason.HEURISTIC or is_image(item.path):
        PhotoCheckExemption.objects.get_or_create(
            drive_id=item.drive_id,
            external_id=item.external_id,
        )
    item.delete()


def queue_feed() -> None:
    """Feed the backlog after the current transaction commits (#35)."""
    from sources import conf

    if not conf.enabled():
        return
    from sources.tasks import feed_backlog

    transaction.on_commit(lambda: feed_backlog.delay())


def rules_changed(drive: SourceDrive) -> str | None:
    """Called after the path rules or ignored files of ``drive`` changed.

    The next sync becomes a full listing, so newly included files are indexed
    and files that are now excluded or ignored leave the index (never the
    source); then a sync is queued. Returns the task ID or ``None``.
    """
    from sources.sync import request_full_resync

    request_full_resync(drive)
    return queue_sync(drive)
