"""Limit workflow triggers to sources and to a path in them (#206).

Stored in :class:`~sources.models.WorkflowTriggerSourceFilter`, so upstream's
``WorkflowTrigger`` and its migrations stay unchanged. Upstream hooks (marked
``FORK(sources)``): ``documents.matching.document_matches_workflow`` asks
:func:`matches_source_filter` once its own filters match, and the trigger
serializer inherits from :class:`SourceFilterTriggerSerializer`.

Which file counts:

* *Consumption Started*: the indexed file that is being consumed. Everything
  else (uploads, mail, consume folder) is not in a source yet.
* *Document Added*, *Document Updated*, *Tag Assigned* and *Tag Removed*: the current location of the document.

The API fields:

* ``filter_source_drives``: IDs, or ``null`` for any source. ``[]`` limits the
  trigger to no source at all: that is what remains when the selected sources
  are removed, so such a trigger never starts to match everything.
* ``filter_source_path``: as ``source_path`` on ``/api/documents/``
  (:func:`sources.filters.path_condition`), or ``null``.

A client that does not send them leaves the stored values as they are.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from documents.models import WorkflowTrigger
from sources.consumer import LocationSpec
from sources.consumer import is_index_only
from sources.filters import path_matches
from sources.models import DocumentLocation
from sources.models import SourceDrive
from sources.models import WorkflowTriggerSourceFilter
from sources.tag_triggers import TAG_TRIGGER_TYPES

if TYPE_CHECKING:
    from documents.data_models import ConsumableDocument
    from documents.models import Document

FIELDS = ("filter_source_drives", "filter_source_path")

#: Trigger types that can be limited to sources.
TRIGGER_TYPES = frozenset(
    {
        WorkflowTrigger.WorkflowTriggerType.CONSUMPTION,
        WorkflowTrigger.WorkflowTriggerType.DOCUMENT_ADDED,
        WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
        *TAG_TRIGGER_TYPES,
    },
)


# --- matching ---------------------------------------------------------------


def _files_of(document: ConsumableDocument | Document) -> list[tuple[int, str, str]]:
    """Drive ID, short name and path of the document's file in a source."""
    from documents.models import Document

    if isinstance(document, Document):
        return list(
            DocumentLocation.objects.filter(document_id=document.pk).values_list(
                "drive_id",
                "drive__short_name",
                "path",
            ),
        )
    if not is_index_only(document):
        return []
    spec = LocationSpec.from_dict(document.source_location)
    return [
        (pk, short_name, spec.path)
        for pk, short_name in SourceDrive.objects.filter(
            pk=spec.drive_id,
        ).values_list("pk", "short_name")
    ]


def matches_source_filter(
    document: ConsumableDocument | Document,
    trigger: WorkflowTrigger,
) -> tuple[bool, str | None]:
    """Whether the file meets the trigger's source filter, and if not, why."""
    source_filter = WorkflowTriggerSourceFilter.objects.filter(trigger=trigger).first()
    if source_filter is None:
        return True, None
    files = _files_of(document)
    if not files:
        return False, "Document is not in a source"
    if source_filter.only_drives:
        drive_ids = set(source_filter.drives.values_list("pk", flat=True))
        files = [file for file in files if file[0] in drive_ids]
        if not files:
            return False, f"Document is not in any of the sources {sorted(drive_ids)}"
    try:
        matched = any(
            path_matches(source_filter.path, short_name, path)
            for _drive_id, short_name, path in files
        )
    except serializers.ValidationError:  # only if stored past the API
        return False, f"Invalid source path filter {source_filter.path!r}"
    if not matched:
        paths = [path for _drive_id, _short_name, path in files]
        return False, f"Source path {paths} does not match {source_filter.path!r}"
    return True, None


# --- API --------------------------------------------------------------------


def _stored(trigger_id: int | None) -> dict[str, Any]:
    """The API fields of a stored trigger."""
    source_filter = (
        WorkflowTriggerSourceFilter.objects.filter(trigger_id=trigger_id).first()
        if trigger_id is not None
        else None
    )
    if source_filter is None:
        return dict.fromkeys(FIELDS)
    return {
        "filter_source_drives": (
            sorted(source_filter.drives.values_list("pk", flat=True))
            if source_filter.only_drives
            else None
        ),
        "filter_source_path": source_filter.path or None,
    }


def pop_source_filter(validated_data: dict[str, Any]) -> dict[str, Any]:
    """Take the fields that upstream's model does not know; for ``store_…``."""
    return {
        field: validated_data.pop(field) for field in FIELDS if field in validated_data
    }


def store_source_filter(trigger: WorkflowTrigger, values: dict[str, Any]) -> None:
    """Store the given fields, fields that were not sent stay as they are."""
    if not values:
        return
    with transaction.atomic():
        values = _stored(trigger.pk) | values
        drives = values["filter_source_drives"]
        path = values["filter_source_path"] or ""
        if drives is None and not path:
            WorkflowTriggerSourceFilter.objects.filter(trigger=trigger).delete()
            return
        source_filter, _created = WorkflowTriggerSourceFilter.objects.update_or_create(
            trigger=trigger,
            defaults={"only_drives": drives is not None, "path": path},
        )
        source_filter.drives.set(drives or [])


class SourceFilterTriggerSerializer(serializers.Serializer):
    """Adds the source filter to upstream's ``WorkflowTriggerSerializer``."""

    filter_source_drives = serializers.ListField(
        child=serializers.PrimaryKeyRelatedField(queryset=SourceDrive.objects.all()),
        allow_null=True,
        required=False,
        help_text="Only files in these sources; null for any source. An empty "
        "list matches nothing: all selected sources were removed.",
    )
    filter_source_path = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        required=False,
        max_length=255,
        help_text="Only files whose path in the source contains this text or, "
        "with *, ** or ?, matches this pattern.",
    )

    def validate_filter_source_path(self, value: str | None) -> str | None:
        try:
            path_matches(value, "", "/")
        except serializers.ValidationError as exc:
            raise serializers.ValidationError(exc.detail["source_path"]) from exc
        return value or None

    def check_source_filter(self, attrs: dict[str, Any]) -> bool:
        """Whether the trigger is limited to sources; refuses other types."""
        trigger_id = self.instance.pk if self.instance else attrs.get("id")
        values = _stored(trigger_id) | {
            field: attrs[field] for field in FIELDS if field in attrs
        }
        limited = any(value is not None for value in values.values())
        trigger_type = attrs.get("type", getattr(self.instance, "type", None))
        if limited and trigger_type not in TRIGGER_TYPES:
            raise serializers.ValidationError(
                _("This trigger type cannot be limited to sources."),
            )
        return limited

    def to_representation(self, instance: WorkflowTrigger) -> dict[str, Any]:
        return super().to_representation(instance) | _stored(instance.pk)

    def create(self, validated_data: dict[str, Any]) -> WorkflowTrigger:
        source_filter = pop_source_filter(validated_data)
        trigger = super().create(validated_data)
        store_source_filter(trigger, source_filter)
        return trigger

    def update(
        self,
        instance: WorkflowTrigger,
        validated_data: dict[str, Any],
    ) -> WorkflowTrigger:
        source_filter = pop_source_filter(validated_data)
        trigger = super().update(instance, validated_data)
        store_source_filter(trigger, source_filter)
        return trigger
