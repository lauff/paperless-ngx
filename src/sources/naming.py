"""Unique display names of sources (#146).

A source's ``name`` is what people see in the Sources page, the document
locations and the source filter. It must be unique across all sources,
compared case-insensitively after trimming surrounding whitespace.

The ``short_name`` is a different thing: it is the stable first segment of
the ``/<short name>/<path>`` paths that workflows and storage paths use, and
it never changes when a source is renamed.

Uniqueness is enforced by the API and by code that creates sources
automatically, not by a database constraint: a case-insensitive functional
unique index is not available on every supported database.
"""

from __future__ import annotations

from typing import Any

NAME_MAX_LENGTH = 256


def clean_name(name: str) -> str:
    """The stored form of a name: surrounding whitespace removed."""
    return (name or "").strip()


def name_key(name: str) -> str:
    """The form names are compared in."""
    return clean_name(name).casefold()


def name_taken(name: str, *, exclude_pk: int | None = None, model: Any = None) -> bool:
    """Another source already uses ``name`` (case-insensitive)."""
    if model is None:
        from sources.models import SourceDrive

        model = SourceDrive
    key = name_key(name)
    # casefold in Python: SQLite's LOWER() only folds ASCII.
    return any(
        name_key(other) == key
        for other in model.objects.exclude(pk=exclude_pk).values_list(
            "name",
            flat=True,
        )
    )


def _with_suffix(base: str, n: int) -> str:
    suffix = f" ({n})"
    return base[: NAME_MAX_LENGTH - len(suffix)].rstrip() + suffix


def unique_name(name: str, *, exclude_pk: int | None = None, model: Any = None) -> str:
    """``name``, or ``name (2)``, ``name (3)`` … if it is taken."""
    if model is None:
        from sources.models import SourceDrive

        model = SourceDrive
    base = clean_name(name)[:NAME_MAX_LENGTH] or "Source"
    taken = {
        name_key(other)
        for other in model.objects.exclude(pk=exclude_pk).values_list(
            "name",
            flat=True,
        )
    }
    candidate = base
    n = 2
    while name_key(candidate) in taken:
        candidate = _with_suffix(base, n)
        n += 1
    return candidate


def deduplicate_names(model: Any) -> list[tuple[int, str, str]]:
    """Rename sources whose names collide; the oldest (lowest id) keeps it.

    Used by a data migration, so it only takes the (historical) model.
    Returns ``(pk, old name, new name)`` for every renamed source.
    """
    seen: set[str] = set()
    renamed: list[tuple[int, str, str]] = []
    drives = list(model.objects.order_by("pk").values_list("pk", "name"))
    all_keys = {name_key(name) for _pk, name in drives}
    for pk, name in drives:
        base = clean_name(name)[:NAME_MAX_LENGTH] or "Source"
        key = name_key(base)
        if key not in seen:
            seen.add(key)
            if base != name:
                model.objects.filter(pk=pk).update(name=base)
                renamed.append((pk, name, base))
            continue
        n = 2
        candidate = _with_suffix(base, n)
        while name_key(candidate) in seen or name_key(candidate) in all_keys:
            n += 1
            candidate = _with_suffix(base, n)
        seen.add(name_key(candidate))
        model.objects.filter(pk=pk).update(name=candidate)
        renamed.append((pk, name, candidate))
    return renamed
