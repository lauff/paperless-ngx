"""Which storage path a document gets automatically (#214).

Every storage path has a rule (:class:`~sources.models.StoragePathRule`): a
switch, a position in one list, a filter, and an assignment.

1. Rules that are switched off or whose filter does not match drop out, as well
   as storage paths that the owner of the document may not see.
2. Of the remaining *learned* ones the classifier picks at most one.
3. The first rule in the list that applies wins: an *always* rule, or the
   learned one that was picked.

:class:`Rules` answers this for documents; :mod:`sources.storage_assignment`
decides when a document is looked at and what happens with the answer.

Upstream's matching fields of ``StoragePath`` are derived from the rule, so
``/api/storage_paths/`` and the training of the classifier stay as they are. A
write to these fields through upstream's code changes the rule
(:func:`columns_written`). See ``_fork/STORAGE_PATHS.md``.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any
from typing import Final

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models import Max
from rest_framework import serializers

from documents.models import MatchingModel
from documents.models import StoragePath
from sources.models import StoragePathRule

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.auth.models import User

    from documents.classifier import DocumentClassifier
    from documents.models import Document

logger = logging.getLogger("paperless.sources.storage_rules")

Assignment = StoragePathRule.Assignment

#: Loads the classifier only if the answer depends on it.
ClassifierLoader = Callable[[], "DocumentClassifier | None"]

#: Upstream's algorithms that compare a text.
TEXT_ALGORITHMS: Final[tuple[int, ...]] = (
    MatchingModel.MATCH_ANY,
    MatchingModel.MATCH_ALL,
    MatchingModel.MATCH_LITERAL,
    MatchingModel.MATCH_REGEX,
    MatchingModel.MATCH_FUZZY,
)

#: The class of the classifier for "none of the learned storage paths".
NO_STORAGE_PATH: Final[int] = -1


# --------------------------------------------------------------------------
# Conditions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Text:
    """Stands in for a document in upstream's ``matches``."""

    text: str

    def get_effective_content(self) -> str:
        return self.text


@dataclass(frozen=True)
class _TextCondition:
    """Stands in for a matching model in upstream's ``matches``."""

    name: str
    match: str
    matching_algorithm: int
    is_insensitive: bool


def _separated(text: str) -> str:
    """``_`` is a letter for upstream's word search, but separates file names."""
    return text.replace("_", " ")


def _text_matches(name: str, condition: dict[str, Any], text: str) -> bool:
    from documents.matching import matches

    match, algorithm = condition["text"], condition["algorithm"]
    if name != "content" and algorithm != MatchingModel.MATCH_REGEX:
        match, text = _separated(match), _separated(text)
    return matches(
        _TextCondition(
            name=name,
            match=match,
            matching_algorithm=algorithm,
            is_insensitive=condition["insensitive"],
        ),
        _Text(text),
    )


def _object_matches(condition: dict[str, Any], pk: int | None) -> bool:
    if condition["match"] == "empty":
        return pk is None
    return (pk in condition["ids"]) == (condition["match"] == "any")


def _date_matches(condition: dict[str, str], day: date) -> bool:
    if isinstance(day, datetime):  # a new document that was not read back yet
        day = day.date()
    first, last = condition.get("from"), condition.get("to")
    return (not first or date.fromisoformat(first) <= day) and (
        not last or day <= date.fromisoformat(last)
    )


class _Facts:
    """What the filters ask of a document, each looked up once at most."""

    def __init__(self, document: Document) -> None:
        self.document = document

    @functools.cached_property
    def content(self) -> str:
        return self.document.get_effective_content() or ""

    @functools.cached_property
    def tag_ids(self) -> set[int]:
        # not from a prefetched cache, which may be older than the change
        return set(
            type(self.document)
            .tags.through.objects.filter(document_id=self.document.pk)
            .values_list("tag_id", flat=True),
        )

    def custom_fields_match(self, query: str) -> bool:
        from documents.filters import CustomFieldQueryParser
        from documents.models import Document

        try:
            condition, annotations = CustomFieldQueryParser("custom_fields").parse(
                query,
            )
        except serializers.ValidationError:  # e.g. the custom field was deleted
            return False
        return (
            Document.objects.filter(pk=self.document.pk)
            .annotate(**annotations)
            .filter(condition)
            .exists()
        )

    def match(self, conditions: dict[str, Any]) -> bool:
        """Whether all conditions are met; the cheap ones are checked first."""
        document = self.document
        for name, pk in (
            ("correspondents", document.correspondent_id),
            ("document_types", document.document_type_id),
            ("owners", document.owner_id),
        ):
            if name in conditions and not _object_matches(conditions[name], pk):
                return False
        if (created := conditions.get("created")) and not _date_matches(
            created,
            document.created,
        ):
            return False
        for name, text in (
            ("title", document.title),
            ("filename", document.original_filename),
        ):
            if name in conditions and not _text_matches(
                name,
                conditions[name],
                text or "",
            ):
                return False
        if tags := conditions.get("tags"):
            if tags.get("any") and self.tag_ids.isdisjoint(tags["any"]):
                return False
            if not self.tag_ids.issuperset(tags.get("all", ())):
                return False
            if not self.tag_ids.isdisjoint(tags.get("none", ())):
                return False
        if "content" in conditions and not _text_matches(
            "content",
            conditions["content"],
            self.content,
        ):
            return False
        return "custom_fields" not in conditions or self.custom_fields_match(
            conditions["custom_fields"],
        )


# --------------------------------------------------------------------------
# Deciding
# --------------------------------------------------------------------------


class Rules:
    """The rules that are switched on, for looking at several documents."""

    def __init__(self) -> None:
        self._rules = list(
            StoragePathRule.objects.filter(enabled=True).select_related("storage_path"),
        )
        self._visible: dict[int, set[int]] = {}

    def __bool__(self) -> bool:
        return bool(self._rules)

    def _matching(self, facts: _Facts, user: User | None) -> list[StoragePathRule]:
        if not self._rules:
            return []
        rules = self._rules
        user = user or facts.document.owner
        if user is not None:
            visible = self._visible.get(user.pk)
            if visible is None:
                from documents.permissions import permitted_object_ids

                visible = self._visible[user.pk] = set(
                    permitted_object_ids(user, StoragePath, "view_storagepath"),
                )
            rules = [rule for rule in rules if rule.storage_path_id in visible]
        return [rule for rule in rules if facts.match(rule.filter)]

    def decide(
        self,
        document: Document,
        load_classifier: ClassifierLoader,
        *,
        learned_before: int | None = None,
    ) -> StoragePathRule | None:
        """The rule that wins, or ``None``.

        ``learned_before``: the learned storage path that the document has. It
        stays the learned one as long as its filter matches, so that a new
        training does not move files.
        """
        matching = self._matching(_Facts(document), None)
        first = next(
            (rule for rule in matching if rule.assignment == Assignment.ALWAYS),
            None,
        )
        learned = [rule for rule in matching if rule.assignment == Assignment.LEARNED]
        if not learned or (first and matching[0] is first):
            return first
        winner = next(
            (rule for rule in learned if rule.storage_path_id == learned_before),
            None,
        ) or _most_probable(learned, document, load_classifier())
        if winner is None:
            return first
        return next(rule for rule in matching if rule is first or rule is winner)

    def applying(
        self,
        document: Document,
        classifier: DocumentClassifier | None,
        user: User | None = None,
    ) -> list[StoragePathRule]:
        """All rules that apply, the one that wins first (for suggestions)."""
        matching = self._matching(_Facts(document), user)
        learned = [rule for rule in matching if rule.assignment == Assignment.LEARNED]
        winner = _most_probable(learned, document, classifier)
        return [
            rule
            for rule in matching
            if rule.assignment == Assignment.ALWAYS or rule is winner
        ]


def _most_probable(
    rules: list[StoragePathRule],
    document: Document,
    classifier: DocumentClassifier | None,
) -> StoragePathRule | None:
    """The learned storage path that wins against the others and against none.

    Only those in ``rules`` compete. Their probabilities are scaled to 100 %, so
    a filter that leaves fewer of them makes the decision easier.
    """
    if not rules or classifier is None:
        return None
    probabilities = _probabilities(classifier, document.suggestion_content)
    candidates = {
        rule.storage_path_id: probabilities[rule.storage_path_id]
        for rule in rules
        if rule.storage_path_id in probabilities
    }
    if not candidates:
        return None
    none = probabilities.get(NO_STORAGE_PATH, 0.0)
    total = none + sum(candidates.values())
    best = max(candidates, key=candidates.__getitem__)
    if (
        total <= 0
        or candidates[best] <= none
        or candidates[best] / total < settings.CLASSIFIER_MATCH_THRESHOLD
    ):
        return None
    return next(rule for rule in rules if rule.storage_path_id == best)


def _probabilities(classifier: DocumentClassifier, content: str) -> dict[int, float]:
    """As upstream's ``predict_storage_path``, but for every storage path."""
    model = classifier.storage_path_classifier
    if model is None:
        return {}
    # With a single class, scikit-learn returns a second column that is not one
    return {
        int(pk): float(probability)
        for pk, probability in zip(
            model.classes_,
            model.predict_proba(classifier._vectorize(content))[0],
            strict=False,
        )
    }


# --------------------------------------------------------------------------
# Rules and upstream's matching fields
# --------------------------------------------------------------------------


def conditions_from_columns(
    match: str,
    algorithm: int,
    *,
    insensitive: bool,
) -> dict[str, Any]:
    """The values of a rule that does what upstream's matching fields say."""
    if algorithm == MatchingModel.MATCH_AUTO:
        return {"enabled": True, "assignment": Assignment.LEARNED, "content": None}
    if algorithm in TEXT_ALGORITHMS and match.strip():
        return {
            "enabled": True,
            "assignment": Assignment.ALWAYS,
            "content": {
                "algorithm": algorithm,
                "text": match,
                "insensitive": insensitive,
            },
        }
    # "None", or a comparison without a text, which never matches. An empty
    # filter would match every document.
    return {"enabled": False}


def _algorithm(rule: StoragePathRule) -> int:
    """The ``matching_algorithm`` that stands for a rule."""
    if not rule.enabled:
        return MatchingModel.MATCH_NONE
    if rule.assignment == Assignment.LEARNED:
        return MatchingModel.MATCH_AUTO
    # "Always" without a condition on the content has no equivalent
    content = rule.filter.get("content")
    return content["algorithm"] if content else MatchingModel.MATCH_NONE


def _write_columns(rule: StoragePathRule) -> None:
    """Derive upstream's fields. Without signals, so nothing comes back."""
    values: dict[str, Any] = {"matching_algorithm": _algorithm(rule), "match": ""}
    if content := rule.filter.get("content"):
        values["match"] = content["text"]
        values["is_insensitive"] = content["insensitive"]
    StoragePath.objects.filter(pk=rule.storage_path_id).update(**values)


def columns_written(storage_path: StoragePath) -> None:
    """Upstream's code saved a storage path: its form, an app, a script.

    Only values that differ from the derived ones mean something. A client that
    sends everything back changes nothing, also for rules it can't represent.
    """
    rule = StoragePathRule.objects.filter(storage_path=storage_path).first()
    if rule is None:
        _create(storage_path)
        return
    algorithm = storage_path.matching_algorithm
    match, insensitive = storage_path.match, storage_path.is_insensitive
    content = rule.filter.get("content")
    if algorithm != _algorithm(rule) or (
        algorithm in TEXT_ALGORITHMS and not match.strip()
    ):
        values = conditions_from_columns(match, algorithm, insensitive=insensitive)
    elif content and (match, insensitive) != (
        content["text"],
        content["insensitive"],
    ):
        values = {
            "content": (
                content | {"text": match, "insensitive": insensitive}
                if match.strip()
                else None
            ),
        }
    else:
        return
    if "content" in values:
        conditions = {k: v for k, v in rule.filter.items() if k != "content"}
        if new := values.pop("content"):
            conditions["content"] = new
        values["filter"] = conditions
    for name, value in values.items():
        setattr(rule, name, value)
    rule.save(update_fields=list(values))
    if rule.filter.get("content"):
        _write_columns(rule)


def _values_for(storage_path: Any) -> dict[str, Any]:
    values = conditions_from_columns(
        storage_path.match,
        storage_path.matching_algorithm,
        insensitive=storage_path.is_insensitive,
    )
    content = values.pop("content", None)
    return values | {"filter": {"content": content} if content else {}}


def _create(storage_path: StoragePath) -> StoragePathRule:
    with transaction.atomic():
        rule, _created = StoragePathRule.objects.get_or_create(
            storage_path=storage_path,
            defaults=_values_for(storage_path) | {"position": _new_position()},
        )
    return rule


def _new_position() -> int:
    """The end of the list, but above a rule there that matches everything."""
    last = StoragePathRule.objects.filter(enabled=True).last()
    if last is not None and is_catch_all(last):
        StoragePathRule.objects.filter(position__gte=last.position).update(
            position=F("position") + 1,
        )
        return last.position
    highest = StoragePathRule.objects.aggregate(Max("position"))["position__max"]
    return 0 if highest is None else highest + 1


def is_catch_all(rule: StoragePathRule) -> bool:
    return rule.enabled and rule.assignment == Assignment.ALWAYS and not rule.filter


def rule_of(storage_path: StoragePath) -> StoragePathRule:
    rule = StoragePathRule.objects.filter(storage_path=storage_path).first()
    return rule or _create(storage_path)


def add_missing(
    storage_paths: Any = StoragePath,
    rules: Any = StoragePathRule,
) -> None:
    """Rules for storage paths without one, in the order used so far: by name.

    The migration passes its own models.
    """
    highest = rules.objects.aggregate(Max("position"))["position__max"]
    missing = storage_paths.objects.exclude(
        pk__in=rules.objects.values("storage_path"),
    ).order_by("name", "pk")
    rules.objects.bulk_create(
        rules(storage_path=storage_path, position=position, **_values_for(storage_path))
        for position, storage_path in enumerate(
            missing,
            start=0 if highest is None else highest + 1,
        )
    )


def change(storage_path: StoragePath, values: dict[str, Any]) -> StoragePathRule:
    """Set ``enabled``, ``assignment`` and ``filter``, whichever are given.

    Assigns nothing: documents follow with their next change, or on request.
    """
    with transaction.atomic():
        rule = rule_of(storage_path)
        for name, value in values.items():
            setattr(rule, name, value)
        rule.save(update_fields=list(values))
        _write_columns(rule)
    return rule


def reorder(storage_path_ids: Iterable[int]) -> None:
    """Put these rules in the given order.

    They share the places they have now, so that rules the user does not see
    stay where they are.
    """
    wanted = list(dict.fromkeys(storage_path_ids))
    with transaction.atomic():
        everything = list(StoragePathRule.objects.select_for_update())
        rules = {rule.storage_path_id: rule for rule in everything}
        order = iter([rules[pk] for pk in wanted if pk in rules])
        moved = set(wanted)
        for position, current in enumerate(everything):
            rule = next(order) if current.storage_path_id in moved else current
            if rule.position != position:
                StoragePathRule.objects.filter(pk=rule.pk).update(position=position)


def unreachable() -> set[int]:
    """Storage paths below a rule that matches everything."""
    result: set[int] = set()
    covered = False
    for rule in StoragePathRule.objects.filter(enabled=True):
        if covered:
            result.add(rule.storage_path_id)
        covered = covered or is_catch_all(rule)
    return result
