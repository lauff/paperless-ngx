"""Filter documents by the source they are indexed from (#142).

``SourceDocumentFilterSet`` is a base class of upstream's
``documents.filters.DocumentFilterSet`` (one marked line there), so the
parameters below are available on ``GET /api/documents/`` and everywhere else
that filter set is used (full-text search, saved views, bulk selection).

* ``source_drive__id__in=1,2`` - a location in any of these drives
* ``source_drive__id__all=1,2`` - locations in all of these drives
* ``source_drive__id__none=1,2`` - no location in these drives
* ``is_indexed=true|false`` - any location at all / none (uploads that only
  live in paperless' own storage)

Only live locations count: ``DocumentLocation.objects`` hides the
soft-deleted locations of trashed documents. Malformed ID lists are ignored
like upstream's ``ObjectFilter`` does.

``SOURCES_RULE_TYPES`` are the matching saved-view filter rule types. They
start at 1000 so they never collide with upstream's numbers. The saved-view
serializer accepts them (marked lines in ``documents.serialisers``); the
model choices, and with them upstream's migrations, stay unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Exists
from django.db.models import OuterRef
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import BooleanFilter
from django_filters.rest_framework import Filter
from django_filters.rest_framework import FilterSet
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from sources.models import DocumentLocation

if TYPE_CHECKING:
    from django.db.models import QuerySet

#: Saved-view rule types of the fork, see the module docstring.
FILTER_SOURCE_DRIVE_ALL = 1000
FILTER_SOURCE_DRIVE_ANY = 1001
FILTER_SOURCE_DRIVE_NONE = 1002
FILTER_IS_INDEXED = 1003

SOURCES_RULE_TYPES = [
    (FILTER_SOURCE_DRIVE_ALL, _("has source drives all")),
    (FILTER_SOURCE_DRIVE_ANY, _("has source drive in")),
    (FILTER_SOURCE_DRIVE_NONE, _("does not have source drive")),
    (FILTER_IS_INDEXED, _("is indexed from a source")),
]


def add_source_rule_types(field: serializers.ChoiceField) -> None:
    """Accept ``SOURCES_RULE_TYPES`` in a saved-view rule's ``rule_type``.

    Called by upstream's ``SavedViewFilterRuleSerializer``. Only the choices
    of the serializer field grow, so the schema keeps upstream's shape (an
    enum plus the model field's bounds) with the new values added.
    """
    known = {value for value, _label in field.choices.items()}
    field.choices = [
        *field.choices.items(),
        *((value, label) for value, label in SOURCES_RULE_TYPES if value not in known),
    ]


def parse_ids(value: str | None) -> list[int] | None:
    """Comma-separated IDs, or ``None`` when empty or malformed."""
    if not value:
        return None
    try:
        return [int(part) for part in value.split(",")]
    except ValueError:
        return None


def has_location(**lookups) -> Exists:
    """``Exists`` for a live location of the outer document."""
    return Exists(
        DocumentLocation.objects.filter(document=OuterRef("pk"), **lookups),
    )


@extend_schema_field(serializers.CharField)
class SourceDriveFilter(Filter):
    """Filter by comma-separated drive IDs: ``any``, ``all`` or ``none``."""

    def __init__(self, *, mode: str, **kwargs) -> None:
        super().__init__(**kwargs)
        if mode not in {"any", "all", "none"}:  # pragma: no cover
            raise ValueError(mode)
        self.mode = mode

    def filter(self, qs: QuerySet, value: str | None) -> QuerySet:
        drive_ids = parse_ids(value)
        if drive_ids is None:
            return qs
        if self.mode == "any":
            return qs.filter(has_location(drive_id__in=drive_ids))
        if self.mode == "none":
            return qs.exclude(has_location(drive_id__in=drive_ids))
        for drive_id in dict.fromkeys(drive_ids):
            qs = qs.filter(has_location(drive_id=drive_id))
        return qs


class SourceDocumentFilterSet(FilterSet):
    """Source filters for documents; mixed into upstream's filter set."""

    source_drive__id__in = SourceDriveFilter(
        mode="any",
        label="Has a location in any of these source drives",
    )
    source_drive__id__all = SourceDriveFilter(
        mode="all",
        label="Has locations in all of these source drives",
    )
    source_drive__id__none = SourceDriveFilter(
        mode="none",
        label="Has no location in these source drives",
    )
    is_indexed = BooleanFilter(
        method="filter_is_indexed",
        label="Is indexed from a source",
    )

    def filter_is_indexed(self, qs: QuerySet, name: str, value: bool | None):  # noqa: FBT001
        if value is None:
            return qs
        indexed = has_location()
        return qs.filter(indexed) if value else qs.exclude(indexed)
