"""One file, one document (#188): recognizing files that were moved by hand.

Every file in a source is a document of its own; files with the same content
are separate documents, like upstream's duplicates. The content alone
therefore never links a file to an existing document. The exception is a file
that was **moved**: its document, with all metadata, has to follow it.

Within a source the adapter recognizes moves (stable IDs, inodes). Between
sources, and in sources without stable IDs, a move looks like a new file plus
a deleted one, in any order. What tells it from a copy is whether the old file
still exists (:func:`resolve`):

1. The old file is known to be gone: the new file takes over its document,
   also from the trash.
2. The old file is still listed: its source is asked. Gone means moved,
   present means copied.
3. The old source can't be reached: the new file waits
   (:func:`sources.backlog.hold`), at most :data:`MOVE_WINDOW`.
4. The old file disappears after the copy was indexed: the old document takes
   over the file and the untouched new document is removed
   (:func:`follow_copy`), within :data:`MOVE_WINDOW`.

One file takes over exactly one document. A document whose original is stored
by paperless is never taken over, and one that a user moved to the trash only
if the file reappears in the same source.

Nothing here touches a file in a source.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
from dataclasses import dataclass
from dataclasses import replace
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from documents.models import Document
from documents.permissions import get_permission_grantees
from sources import deletion
from sources import ignoring
from sources.consumer import LocationSpec
from sources.exceptions import SourceError
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.ownership import share_with_source
from sources.versions import newest_version

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger("paperless.sources.moves")

Status = DocumentLocation.Status

#: How long a new file waits for the source of an identical file, and how long
#: after a copy was indexed its original may disappear to count as moved.
MOVE_WINDOW = datetime.timedelta(hours=24)

#: Identical files that are looked up in their source for one new file. More
#: only happens with many copies of the same file; :func:`follow_copy` still
#: recognizes a move among them once the sync reports the old file as gone.
MAX_CHECKS = 10


@dataclass(frozen=True)
class Candidate:
    """A document whose file may have been moved."""

    document: Document
    #: ``None`` if the source of the document was removed.
    location: DocumentLocation | None

    @property
    def gone(self) -> bool:
        return self.location is None or self.location.status == Status.DELETED

    @property
    def trashed_on_purpose(self) -> bool:
        """In the trash because of a user, not because the file is gone."""
        if self.document.deleted_at is None or self.location is None:
            return False
        if self.location.status != Status.DELETED:
            return True
        gone_at = self.location.gone_at
        return gone_at is not None and self.document.deleted_at < gone_at


@dataclass(frozen=True)
class Decision:
    """What to do with a new file; with neither field set it is a new document."""

    take_over: Candidate | None = None
    wait_for: SourceDrive | None = None


# --------------------------------------------------------------------------
# Which document
# --------------------------------------------------------------------------


def _content_query(spec: LocationSpec) -> Q:
    query = Q()
    if spec.sha256:
        query |= Q(sha256=spec.sha256)
    if spec.source_hash and spec.size is not None:
        query |= Q(size=spec.size, source_hash=spec.source_hash)
    return query


def _stored(document: Document) -> bool:
    """Whether paperless stores the original itself."""
    return bool(document.filename)


def _without_source(sha256: str) -> Iterable[Candidate]:
    """Documents of a source that was removed, found by their checksum."""
    matches = Document.global_objects.filter(
        Q(filename__isnull=True) | Q(filename=""),
        checksum=sha256,
    ).select_related("root_document")
    roots = {
        root.pk: root
        for root in (document.root_document or document for document in matches)
    }
    with_location = set(
        DocumentLocation.global_objects.filter(document_id__in=roots).values_list(
            "document_id",
            flat=True,
        ),
    )
    for pk, root in roots.items():
        if (
            pk not in with_location
            and not _stored(root)
            and newest_version(root).checksum == sha256
        ):
            yield Candidate(root, None)


def find_candidates(spec: LocationSpec) -> list[Candidate]:
    """Documents with the content of ``spec``, the best match first."""
    query = _content_query(spec)
    if not query:
        return []
    matches = list(
        DocumentLocation.global_objects.filter(query)
        .exclude(document__filename__gt="")
        .select_related("document", "drive", "drive__account"),
    )
    # A leftover record of a document that has a file elsewhere says nothing.
    alive = set(
        DocumentLocation.global_objects.filter(
            document_id__in={match.document_id for match in matches},
        )
        .exclude(status=Status.DELETED)
        .values_list("document_id", flat=True),
    )
    candidates = [
        Candidate(match.document, match)
        for match in matches
        if match.status != Status.DELETED or match.document_id not in alive
    ]
    if spec.sha256:
        candidates.extend(_without_source(spec.sha256))
    name = spec.path.rsplit("/", 1)[-1]

    def preference(candidate: Candidate) -> tuple:
        location = candidate.location
        if location is None:
            return (2, 0.0, candidate.document.pk)
        same_place = location.drive_id == spec.drive_id and location.path == spec.path
        rank = 0 if same_place else 1 if location.file_name == name else 2
        gone_at = location.gone_at.timestamp() if location.gone_at else 0.0
        return (rank, -gone_at, candidate.document.pk)

    return sorted(candidates, key=preference)


def _may_take_over(candidate: Candidate, spec: LocationSpec) -> bool:
    location = candidate.location
    if location is None:
        return True
    if ignoring.ignored_file(location) is not None:
        # Its file is still there, it just must not be indexed: this is a copy.
        return False
    if deletion.was_deleted(candidate.document.pk) and candidate.trashed_on_purpose:
        # Only the user's own copy of it from the recycle bin brings it back.
        return (location.drive_id, location.path) == (spec.drive_id, spec.path)
    if location.drive_id != spec.drive_id:
        return not candidate.trashed_on_purpose
    # the file itself is not an older copy of itself
    return candidate.gone or location.external_id != spec.external_id


def resolve(spec: LocationSpec) -> Decision:
    """Whether the new file described by ``spec`` is a moved one.

    Needs a hash in ``spec``. May ask other sources, so it must not run inside
    a database transaction.
    """
    candidates = [c for c in find_candidates(spec) if _may_take_over(c, spec)]
    for candidate in candidates:
        if candidate.gone:
            return Decision(take_over=candidate)
    unreachable: SourceDrive | None = None
    for candidate in candidates[:MAX_CHECKS]:
        location = candidate.location
        try:
            exists = location.drive.get_adapter().exists(location.as_item())
        except (SourceError, OSError) as exc:
            logger.info("Cannot check whether %s still exists: %s", location, exc)
            unreachable = unreachable or location.drive
            continue
        if not exists:
            return Decision(take_over=candidate)
    return Decision(wait_for=unreachable)


# --------------------------------------------------------------------------
# Taking over
# --------------------------------------------------------------------------


def _lock(candidate: Candidate) -> bool:
    """Lock the document; ``False`` if it changed since it was looked up."""
    document = (
        Document.global_objects.select_for_update()
        .filter(pk=candidate.document.pk)
        .first()
    )
    if document is None or _stored(document):
        return False
    rows = DocumentLocation.global_objects.filter(document=document)
    if candidate.location is None:
        return not rows.exists()
    seen = candidate.location
    return rows.filter(
        pk=seen.pk,
        drive_id=seen.drive_id,
        external_id=seen.external_id,
        status=seen.status,
    ).exists()


def take_over(candidate: Candidate, spec: LocationSpec) -> DocumentLocation | None:
    """Let the document of ``candidate`` follow its file to ``spec``.

    The document leaves the trash and keeps its owner; the people of another
    source additionally get access (#179). ``None`` if the document was changed
    meanwhile, e.g. taken over by another copy of the file.
    """
    old = candidate.location
    with transaction.atomic():
        if not _lock(candidate):
            return None
        location = store_location(
            candidate.document,
            replace(spec, location_id=old.pk if old else None),
        )
        DocumentLocation.global_objects.filter(
            document_id=location.document_id,
            status=Status.DELETED,
        ).exclude(pk=location.pk).delete()
        if old is None or old.drive_id != spec.drive_id:
            share_with_source(location.document, spec.drive_id)
    logger.info(
        "%s was moved to %s, document %s follows it",
        old or "A file of a removed source",
        location,
        location.document_id,
    )
    return location


# --------------------------------------------------------------------------
# Copied first, deleted later
# --------------------------------------------------------------------------


def metadata_state(document: Document) -> str:
    """A hash of everything a user or a program can change on a document."""
    grants = get_permission_grantees(Document, [document.pk])[document.pk]
    state = {
        "title": document.title,
        "content": document.content,
        "correspondent": document.correspondent_id,
        "document_type": document.document_type_id,
        "storage_path": document.storage_path_id,
        "created": str(document.created),
        "asn": document.archive_serial_number,
        "owner": document.owner_id,
        "tags": sorted(document.tags.values_list("pk", flat=True)),
        "custom_fields": sorted(
            (instance.field_id, str(instance.value))
            for instance in document.custom_fields.select_related("field")
        ),
        "notes": sorted(document.notes.values_list("pk", flat=True)),
        "share_links": sorted(document.share_links.values_list("pk", flat=True)),
        "bundles": sorted(document.share_link_bundles.values_list("pk", flat=True)),
        "versions": sorted(document.versions.values_list("pk", flat=True)),
        "permissions": {
            f"{action}.{kind}": sorted(ids)
            for action, kinds in grants.items()
            for kind, ids in kinds.items()
        },
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def follow_copy(old: DocumentLocation) -> bool:
    """The file ``old`` is gone. Was it copied elsewhere shortly before?

    Then its document takes over the copy, and the document created for the
    copy, which nobody has changed yet, is removed. Returns whether it did.
    """
    if not old.sha256 or old.deleted_at is not None:
        return False
    copies = (
        DocumentLocation.objects.filter(
            sha256=old.sha256,
            status=Status.PRESENT,
            created__gte=max(timezone.now() - MOVE_WINDOW, old.created),
        )
        .exclude(document_id=old.document_id)
        .exclude(indexed_state="")
        .select_related("document")
    )
    ordered = sorted(
        copies,
        key=lambda copy: (copy.file_name != old.file_name, -copy.created.timestamp()),
    )
    return any(_replace_copy(Candidate(old.document, old), copy) for copy in ordered)


def _replace_copy(candidate: Candidate, copy: DocumentLocation) -> bool:
    with transaction.atomic():
        new = Document.objects.select_for_update().filter(pk=copy.document_id).first()
        if (
            new is None
            or _stored(new)
            or metadata_state(new) != copy.indexed_state
            or not DocumentLocation.objects.filter(
                pk=copy.pk,
                document_id=new.pk,
                external_id=copy.external_id,
                status=Status.PRESENT,
            ).exists()
            or not _lock(candidate)
        ):
            return False
        spec = LocationSpec.of(copy)
        copy.hard_delete()  # frees the file for the old document
        location = take_over(candidate, spec)
        if location is None:  # pragma: no cover - both rows are locked
            transaction.set_rollback(True)
            return False
        new.delete()
        _discard(new.pk)
    logger.info(
        "Document %s was created for a copy of a moved file, removing it",
        new.pk,
    )
    return True


def _discard(document_id: int) -> None:
    """Remove an unused document for good once the transaction is through."""
    from sources.tasks import discard_document

    transaction.on_commit(lambda: discard_document.delay(document_id))


def consumption_finished(token: str) -> None:
    """A new file was indexed, all workflows ran (backlog row ``token``).

    Remembers the state of its document, and catches up if the original
    disappeared while the copy was being processed.
    """
    item = PendingItem.objects.filter(
        token=token,
        status=PendingItem.Status.DONE,
        kind=PendingItem.Kind.NEW,
    ).first()
    if item is None:
        return
    location = (
        DocumentLocation.objects.filter(
            drive_id=item.drive_id,
            external_id=item.spec.get("external_id") or "",
            path=item.path,
            status=Status.PRESENT,
        )
        .select_related("document")
        .first()
    )
    if location is None or _stored(location.document):
        return
    location.indexed_state = metadata_state(location.document)
    location.save(update_fields=["indexed_state"])
    spec = LocationSpec.of(location)
    for candidate in find_candidates(spec):
        old = candidate.location
        if (
            old is not None
            and candidate.gone
            and old.gone_at is not None
            and item.claimed_at is not None
            and old.gone_at >= item.claimed_at
            and _may_take_over(candidate, spec)
            and _replace_copy(candidate, location)
        ):
            return
