"""Move documents to their storage path on request (#195).

A file moves when the target of its document changes. Documents that were indexed
before their source got a mode that allows moving therefore stay where they are,
until somebody asks for it here.

:func:`plan` says for a selection what would happen, without asking the sources:
which files move where, which end up merged with an identical file, and which
stay and why. :func:`start` hands the movable ones to the queue of file operations
(:mod:`sources.fileops`), where the limit for large changes and everything else
applies as for any other change.
"""

from __future__ import annotations

import functools
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from django.db import transaction

from documents.models import Document
from sources import conf
from sources import fileops
from sources import merging
from sources import targets
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import StoragePathTarget
from sources.pathrules import RuleSet
from sources.targets import TargetError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sources.targets import Target

Kind = FileOperation.Kind
Status = FileOperation.Status

#: More at once would take longer than a request may.
MAX_DOCUMENTS = 5000

NO_STORAGE_PATH = "The document has no storage path."
NO_PERMISSION = "You may not change this document."
BUSY = "The file is being indexed or moved right now."


@dataclass(frozen=True)
class Move:
    """A file that would be moved or renamed."""

    document: Document
    kind: str
    target: Target
    old_drive_name: str | None
    old_path: str
    #: Has an inbox tag: moves as soon as there is none left.
    waiting: bool
    #: Path of the same file in the target folder: only that one is kept.
    identical_file: str | None = None


@dataclass(frozen=True)
class Stay:
    """A file that can't be moved."""

    document: Document
    path: str
    reason: str


@dataclass
class Plan:
    moves: list[Move] = field(default_factory=list)
    refused: list[Stay] = field(default_factory=list)
    #: Files that are at the place of their storage path already.
    in_place: int = 0

    @property
    def needs_confirmation(self) -> bool:
        limit = conf.confirm_file_changes_above()
        return bool(limit) and sum(not m.waiting for m in self.moves) > limit


def plan(document_ids: Iterable[int], *, changeable: Iterable[int]) -> Plan:
    """What moving ``document_ids`` to their storage path would do.

    ``changeable``: those of them that the user may change.
    """
    result = Plan()
    changeable = set(changeable)
    documents = _documents(document_ids)
    locations = {
        location.document_id: location
        for location in DocumentLocation.objects.filter(
            document_id__in=[document.pk for document in documents],
            status=DocumentLocation.Status.PRESENT,
        ).select_related("drive__account")
    }
    rules = functools.cache(RuleSet.from_drive)
    neighbors = _Neighbors(documents, locations)
    for document in documents:
        location = None if document.filename else locations.get(document.pk)
        path = location.path if location else document.filename or ""
        operation = getattr(document, "file_operation", None)
        if document.storage_path is None:
            result.refused.append(Stay(document, path, NO_STORAGE_PATH))
            continue
        if operation is not None and (
            operation.indexing or operation.status == Status.RUNNING
        ):
            result.refused.append(Stay(document, path, BUSY))
            continue
        try:
            target = target_of(document, location, rules)
        except TargetError as exc:
            result.refused.append(Stay(document, path, str(exc)))
            continue
        if target is None:
            result.in_place += 1
            continue
        if document.pk not in changeable:
            result.refused.append(Stay(document, path, NO_PERMISSION))
            continue
        waiting = not fileops.is_released(document)
        result.moves.append(
            Move(
                document=document,
                kind=fileops.kind_of(location, target),
                target=target,
                old_drive_name=location.drive.name if location else None,
                old_path=location.path if location else "",
                waiting=waiting,
                identical_file=(
                    None if waiting else neighbors.move(document, location, target)
                ),
            ),
        )
    return result


def start(moves: Iterable[Move]) -> int:
    """Move the files of a :func:`plan`. Returns how many were planned."""
    count = 0
    for move in moves:
        with transaction.atomic():
            count += fileops.move_to_target(move.document.pk)
    return count


def _documents(ids: Iterable[int]) -> list[Document]:
    """In the order in which their files will be moved."""
    documents = (
        Document.objects.filter(pk__in=ids, root_document__isnull=True)
        .select_related(
            "file_operation",
            "storage_path",
            "correspondent",
            "document_type",
            "owner",
        )
        .prefetch_related("tags")
        .order_by("pk")
    )
    return sorted(
        documents,
        key=lambda document: (
            operation.pk
            if (operation := getattr(document, "file_operation", None))
            else float("inf"),
            document.pk,
        ),
    )


def target_of(
    document: Document,
    location: DocumentLocation | None,
    rules: functools._lru_cache_wrapper[RuleSet],
) -> Target | None:
    """Where the file has to go; ``None`` if it is there or has no other place."""
    if location is None and not document.filename:
        raise TargetError("The file of the document is not available.")
    wish = targets.wanted(document)
    if location is None:
        # Paperless' own storage is sorted by upstream
        if not wish.path:
            return None
        return targets.upload_target(document, wish, rules=rules)
    target = targets.move_target(document, location, wish, rules=rules)
    return None if targets.is_current(location, target) else target


class _Neighbors:
    """Which files are in which folder, while the moves are carried out."""

    def __init__(
        self,
        documents: list[Document],
        locations: dict[int, DocumentLocation],
    ) -> None:
        hashes = {document.pk: document.checksum for document in documents}
        hashes |= {pk: location.sha256 for pk, location in locations.items()}
        self._hashes = hashes
        #: (source or ``None`` for paperless, folder, content) -> document -> path
        self._files: dict[tuple, dict[int, str]] = defaultdict(dict)
        contents = {sha256 for sha256 in hashes.values() if sha256}
        for location in DocumentLocation.objects.filter(
            sha256__in=contents,
            status=DocumentLocation.Status.PRESENT,
        ):
            self._add(
                location.drive_id,
                location.path,
                location.sha256,
                location.document_id,
            )
        for pk, filename, checksum in (
            Document.objects.filter(
                checksum__in=contents,
                filename__isnull=False,
                root_document__isnull=True,
                versions__isnull=True,
            )
            .exclude(filename="")
            .values_list("pk", "filename", "checksum")
        ):
            self._add(None, f"/{filename}", checksum, pk)

    def _key(self, drive_id: int | None, path: str, sha256: str) -> tuple:
        return (drive_id, str(PurePosixPath(path).parent), sha256)

    def _add(self, drive_id: int | None, path: str, sha256: str, pk: int) -> None:
        self._files[self._key(drive_id, path, sha256)][pk] = path

    def move(
        self,
        document: Document,
        location: DocumentLocation | None,
        target: Target,
    ) -> str | None:
        """Move the file; returns the path of the identical one it is merged into."""
        sha256 = self._hashes.get(document.pk)
        if not sha256:
            return None
        drive_id = None if target.to_paperless else target.drive.pk
        new = self._key(drive_id, target.path, sha256)
        old = (
            self._key(location.drive_id, location.path, sha256)
            if location is not None
            else self._key(None, f"/{document.filename}", sha256)
        )
        if new == old:
            return None  # renaming never merges
        found = next(
            (
                (pk, path)
                for pk, path in self._files[new].items()
                if merging.may_merge(document, Document.objects.get(pk=pk))
            ),
            None,
        )
        self._files[old].pop(document.pk, None)
        if found is not None:
            return found[1]
        self._files[new][document.pk] = target.path
        return None


def available() -> bool:
    """Whether there is any source that files could be moved in or into."""
    from sources.models import SourceDrive

    return conf.enabled() and (
        SourceDrive.objects.filter(
            mode__in=(
                SourceDrive.Mode.MOVE_RENAME,
                SourceDrive.Mode.MOVE_RENAME_DELETE,
            ),
        ).exists()
        or StoragePathTarget.objects.filter(
            location=StoragePathTarget.Location.SOURCE,
            drive__isnull=False,
        ).exists()
    )
