"""Dry runs of path rules: preview a drive's files and test single paths.

Used by the REST API (#53) while a source is added or its rules are edited.
Nothing here writes to a source or to the database: the file listing comes
from :meth:`SourceAdapter.list_paths`, which keeps no state.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from sources.adapters import normalize_path
from sources.pathrules import InvalidRule
from sources.pathrules import Rule
from sources.pathrules import RuleSet
from sources.pathrules import normalize

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sources.models import SourceDrive
    from sources.services import RuleSpec

#: Upper bound of files listed for one preview.
PREVIEW_MAX_FILES = 50_000
#: Number of sample paths returned per group.
PREVIEW_SAMPLES = 25


class RuleErrors(ValueError):
    """One or more rules are invalid. ``errors`` maps list index -> message."""

    def __init__(self, errors: dict[int, str]) -> None:
        self.errors = errors
        super().__init__("; ".join(f"rule {i}: {m}" for i, m in errors.items()))


@dataclass
class CompiledRules:
    """A rule set plus the position of each rule in the input list."""

    ruleset: RuleSet
    rules: list[Rule]

    def index_of(self, rule: Rule | None) -> int | None:
        if rule is None:
            return None
        for i, candidate in enumerate(self.rules):
            if candidate is rule:
                return i
        return None  # pragma: no cover - rule always comes from self.rules


def compile_rules(
    drive: SourceDrive,
    specs: Iterable[RuleSpec] | None = None,
) -> CompiledRules:
    """Compile ``specs`` (or the drive's stored rules if ``None``).

    ``drive`` may be unsaved; it is only used to translate native absolute
    paths through its adapter. Raises :class:`RuleErrors`.
    """
    if specs is None:
        rules = [Rule(r.kind, r.expression, r) for r in drive.path_rules.all()]
    else:
        adapter = _adapter_or_none(drive)
        rules = []
        errors: dict[int, str] = {}
        for i, spec in enumerate(specs):
            try:
                expression = normalize(drive, spec["expression"], adapter=adapter)
            except InvalidRule as exc:
                errors[i] = str(exc)
                continue
            rules.append(Rule(spec["kind"], expression))
        if errors:
            raise RuleErrors(errors)
    try:
        ruleset = RuleSet(rules, case_sensitive=drive.case_sensitive)
    except InvalidRule as exc:  # unknown kind
        raise RuleErrors({0: str(exc)}) from exc
    return CompiledRules(ruleset=ruleset, rules=rules)


def _adapter_or_none(drive: SourceDrive):
    from sources.exceptions import UnknownAdapter

    try:
        return drive.get_adapter()
    except UnknownAdapter:
        return None


@dataclass
class Preview:
    total: int = 0
    included: int = 0
    excluded: int = 0
    truncated: bool = False
    limit: int = PREVIEW_MAX_FILES
    included_samples: list[str] = field(default_factory=list)
    excluded_samples: list[dict] = field(default_factory=list)
    #: Files decided by each rule, by rule index (include rules count the
    #: files they let in, exclude rules the files they removed).
    rule_counts: list[int] = field(default_factory=list)
    #: Files that matched no include rule.
    not_included: int = 0


def preview(
    drive: SourceDrive,
    specs: Iterable[RuleSpec] | None = None,
    *,
    limit: int = PREVIEW_MAX_FILES,
    samples: int = PREVIEW_SAMPLES,
) -> Preview:
    """List the drive's files and evaluate the rules for each.

    Raises :class:`RuleErrors`, ``PreviewNotSupported``, ``SourceUnavailable``
    or ``AuthExpired``.
    """
    compiled = compile_rules(drive, specs)
    adapter = drive.get_adapter()
    result = Preview(limit=limit, rule_counts=[0] * len(compiled.rules))
    for path in adapter.list_paths(limit=limit + 1):
        if result.total >= limit:
            result.truncated = True
            break
        result.total += 1
        decision = compiled.ruleset.evaluate(path)
        index = compiled.index_of(decision.rule)
        if index is not None:
            result.rule_counts[index] += 1
        if decision.included:
            result.included += 1
            if len(result.included_samples) < samples:
                result.included_samples.append(path)
        else:
            result.excluded += 1
            if index is None:
                result.not_included += 1
            if len(result.excluded_samples) < samples:
                result.excluded_samples.append({"path": path, "rule": index})
    return result


@dataclass
class TestResult:
    path: str
    included: bool
    rule: int | None
    kind: str | None
    expression: str | None


def test_path(
    drive: SourceDrive,
    path: str,
    specs: Iterable[RuleSpec] | None = None,
) -> TestResult:
    """Would ``path`` be indexed, and which rule decided?

    ``path`` is a source path or a native absolute path of the drive. Raises
    :class:`RuleErrors` for bad rules and ``ValueError`` for a bad path.
    """
    compiled = compile_rules(drive, specs)
    source_path = _to_source_path(drive, path)
    decision = compiled.ruleset.evaluate(source_path)
    rule = decision.rule
    return TestResult(
        path=source_path,
        included=decision.included,
        rule=compiled.index_of(rule),
        kind=rule.kind if rule else None,
        expression=rule.expression if rule else None,
    )


# pytest would otherwise try to collect the helper above
test_path.__test__ = False  # type: ignore[attr-defined]
TestResult.__test__ = False  # type: ignore[attr-defined]


def _to_source_path(drive: SourceDrive, path: str) -> str:
    value = path.strip()
    if not value:
        msg = "Empty path"
        raise ValueError(msg)
    adapter = _adapter_or_none(drive)
    if adapter is not None:
        native = adapter.native_to_source_path(value)
        if native is not None:
            value = native
    return normalize_path(value)
