"""Filter documents by the source they are indexed from (#142) and by path (#169).

``SourceDocumentFilterSet`` is a base class of upstream's
``documents.filters.DocumentFilterSet`` (one marked line there), so the
parameters below are available on ``GET /api/documents/`` and everywhere else
that filter set is used (full-text search, saved views, bulk selection).

* ``source_drive__id__in=1,2`` - a location in any of these drives
* ``source_drive__id__all=1,2`` - locations in all of these drives; kept for
  existing clients, a document has only one file (#188)
* ``source_drive__id__none=1,2`` - no location in these drives
* ``is_indexed=true|false`` - any location at all / none (uploads that only
  live in paperless' own storage)
* ``source_path=text`` - a location whose source path contains the text or
  matches it as a pattern (``*``, ``**``, ``?``), see :func:`path_condition`.
  Together with ``source_drive__id__in`` or ``__all`` the path has to match in
  the selected drives.

Only live locations count: ``DocumentLocation.objects`` hides the
soft-deleted locations of trashed documents. Malformed ID lists are ignored
like upstream's ``ObjectFilter`` does.

``SOURCES_RULE_TYPES`` are the matching saved-view filter rule types. They
start at 1000 so they never collide with upstream's numbers. The saved-view
serializer accepts them (marked lines in ``documents.serialisers``); the
model choices, and with them upstream's migrations, stay unchanged.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING
from typing import Any

from django.db import connection
from django.db.models import F
from django.db.models import Q
from django.db.models import TextField
from django.db.models import Value
from django.db.models.functions import Concat
from django.db.models.lookups import IContains
from django.db.models.lookups import IExact
from django.db.models.lookups import IRegex
from django.db.models.lookups import IStartsWith
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import BooleanFilter
from django_filters.rest_framework import CharFilter
from django_filters.rest_framework import Filter
from django_filters.rest_framework import FilterSet
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from documents.models import SavedViewFilterRule
from sources.models import DocumentLocation
from sources.pathrules import InvalidRule
from sources.pathrules import glob_to_regex
from sources.pathrules import normalize

if TYPE_CHECKING:
    from django.db.models import Lookup
    from django.db.models import QuerySet

#: Saved-view rule types of the fork, see the module docstring.
FILTER_SOURCE_DRIVE_ALL = 1000
FILTER_SOURCE_DRIVE_ANY = 1001
FILTER_SOURCE_DRIVE_NONE = 1002
FILTER_IS_INDEXED = 1003
FILTER_SOURCE_PATH = 1004

#: Limit for one pattern; every wildcard multiplies the backtracking work.
MAX_WILDCARDS = 10

SOURCES_RULE_TYPES = [
    (FILTER_SOURCE_DRIVE_ALL, _("has source drives all")),
    (FILTER_SOURCE_DRIVE_ANY, _("has source drive in")),
    (FILTER_SOURCE_DRIVE_NONE, _("does not have source drive")),
    (FILTER_IS_INDEXED, _("is indexed from a source")),
    (FILTER_SOURCE_PATH, _("source path contains")),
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


def convert_all_drives_rules() -> int:
    """Saved views: "in all of these sources" becomes "in any of these" (#188).

    A document has only one file, so the former finds nothing for more than one
    source.
    """
    return SavedViewFilterRule.objects.filter(rule_type=FILTER_SOURCE_DRIVE_ALL).update(
        rule_type=FILTER_SOURCE_DRIVE_ANY,
    )


def parse_ids(value: str | None) -> list[int] | None:
    """Comma-separated IDs, or ``None`` when empty or malformed."""
    if not value:
        return None
    try:
        return [int(part) for part in value.split(",")]
    except ValueError:
        return None


def _folded(expression: Any, text: str, lookup: type[Lookup]) -> Lookup:
    """``expression`` contains / starts with / equals ``text``, ignoring case.

    SQLite's own functions fold ASCII only; its regex function is Python's
    and knows umlauts.
    """
    if connection.vendor == "sqlite":
        before = "" if lookup is IContains else "^"
        after = r"\Z" if lookup is IExact else ""
        return IRegex(expression, f"{before}{re.escape(text)}{after}")
    return lookup(expression, text)


def _contains(text: str) -> Q:
    condition = Q(_folded(F("path"), text, IContains))
    if text.startswith("/"):
        # "/<short name>/<path>": only whole short names, so that "/Tax" does
        # not match everything in a source named "tax-office"
        first, slash, rest = text[1:].partition("/")
        if first:
            in_source = Q(_folded(F("drive__short_name"), first, IExact))
            if slash and rest:
                in_source &= Q(_folded(F("path"), f"/{rest}", IStartsWith))
            condition |= in_source
    return condition


def _pattern_regex(pattern: str) -> str:
    """Regex for a whole source path, in the syntax of the path rules."""
    try:
        return f"^{glob_to_regex(normalize(None, pattern))}$"
    except (InvalidRule, re.error) as exc:
        raise serializers.ValidationError(
            {"source_path": [_("Invalid path pattern.")]},
        ) from exc


def _matches(pattern: str) -> Q:
    regex = _pattern_regex(pattern)
    condition = Q(IRegex(F("path"), regex))
    if pattern.startswith("/"):
        full_path = Concat(
            Value("/"),
            F("drive__short_name"),
            F("path"),
            output_field=TextField(),
        )
        condition |= Q(IRegex(full_path, regex))
    return condition


def _clean_path_text(text: str | None) -> tuple[str, bool]:
    """The text to look for and whether it is a pattern."""
    text = (text or "").strip().replace("\\", "/")
    wildcards = len(re.findall(r"\*+|\?", text))
    if wildcards > MAX_WILDCARDS:
        raise serializers.ValidationError(
            {"source_path": [_("Too many wildcards.")]},
        )
    return text, bool(wildcards)


def path_condition(text: str | None) -> Q:
    """Condition on a location for the ``source_path`` parameter (#169).

    * Without ``*`` and ``?``: the path contains the text.
    * With them: the whole path matches the pattern, in the syntax of the path
      rules (``_fork/PATH_RULES.md``).

    A text or pattern with a leading ``/`` may also start with the short name
    of the source, as in workflow path filters (``/<short name>/<path>``).
    Case is ignored and backslashes count as ``/``. File systems may deliver
    names with decomposed umlauts, so both Unicode forms are searched. Without
    a text the result is an empty (falsy) ``Q``.

    :func:`path_matches` is the same for a single path without the database.
    """
    text, is_pattern = _clean_path_text(text)
    condition = Q()
    if not text:
        return condition
    build = _matches if is_pattern else _contains
    for form in dict.fromkeys(
        (unicodedata.normalize("NFC", text), unicodedata.normalize("NFD", text)),
    ):
        condition |= build(form)
    return condition


def path_matches(text: str | None, short_name: str, path: str) -> bool:
    """Whether ``path`` in the source ``short_name`` meets :func:`path_condition`.

    For files that have no location yet (workflow triggers, #206). An empty
    text matches every path.
    """
    text, is_pattern = _clean_path_text(text)
    if not text:
        return True
    text = unicodedata.normalize("NFC", text)
    path = unicodedata.normalize("NFC", path)
    full_path = f"/{short_name}{path}"
    flags = re.IGNORECASE | re.DOTALL
    if is_pattern:
        regex = re.compile(_pattern_regex(text), flags)
        return bool(
            regex.search(path) or (text.startswith("/") and regex.search(full_path)),
        )
    if re.search(re.escape(text), path, flags):
        return True
    first, _slash, rest = text[1:].partition("/")
    return bool(
        text.startswith("/")
        and first
        and re.match(re.escape(f"/{first}/{rest}"), full_path, flags),
    )


def has_location(*conditions: Q, **lookups) -> Q:
    """The document has a live location that meets all conditions.

    An uncorrelated subquery, so paths are searched once per query. With
    ``EXISTS``, SQLite without statistics scans the whole drive again for every
    document.
    """
    locations = DocumentLocation.objects.filter(*conditions, **lookups)
    return Q(pk__in=locations.order_by().values("document_id"))


@extend_schema_field(serializers.CharField)
class SourceDriveFilter(Filter):
    """Filter by comma-separated drive IDs: ``any``, ``all`` or ``none``.

    ``any`` and ``all`` also require the requested path (#169) in the same
    location.
    """

    def __init__(self, *, mode: str, **kwargs) -> None:
        super().__init__(**kwargs)
        if mode not in {"any", "all", "none"}:  # pragma: no cover
            raise ValueError(mode)
        self.mode = mode

    def filter(self, qs: QuerySet, value: str | None) -> QuerySet:
        drive_ids = parse_ids(value)
        if drive_ids is None:
            return qs
        if self.mode == "none":
            return qs.exclude(has_location(drive_id__in=drive_ids))
        path = path_condition(
            self.parent.form.cleaned_data.get("source_path"),
        )
        if self.mode == "any":
            return qs.filter(has_location(path, drive_id__in=drive_ids))
        for drive_id in dict.fromkeys(drive_ids):
            qs = qs.filter(has_location(path, drive_id=drive_id))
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
    source_path = CharFilter(
        method="filter_source_path",
        max_length=255,  # as the value of a saved-view rule
        label="Has a location whose source path contains this text or matches this pattern",
    )

    def filter_is_indexed(self, qs: QuerySet, name: str, value: bool | None):  # noqa: FBT001
        if value is None:
            return qs
        indexed = has_location()
        return qs.filter(indexed) if value else qs.exclude(indexed)

    def filter_source_path(self, qs: QuerySet, name: str, value: str) -> QuerySet:
        condition = path_condition(value)
        return qs.filter(has_location(condition)) if condition else qs
