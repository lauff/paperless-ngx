"""Dry runs of path rules: preview a drive's files and test single paths.

Used by the REST API (#53) while a source is added or its rules are edited.
Nothing here writes to a source or to the database.

Where the file listing comes from:

* A saved drive whose adapter already mirrors it
  (:meth:`SourceAdapter.known_paths`) is previewed from that mirror, without
  asking the source. While the first sync is still running the preview
  covers the files found so far (``partial``).
* Otherwise :meth:`SourceAdapter.list_paths` lists the source. Only one such
  listing per drive runs at a time (file lock); previews that arrive
  meanwhile wait for it and reuse its result when the listing was slow, so
  editing rules of a large source does not start one listing per keystroke.
* The adapter is marked ``interactive``: when the source throttles, the
  preview fails at once with ``Throttled`` instead of blocking the request.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from filelock import FileLock
from filelock import Timeout

from sources import conf
from sources.adapters import normalize_path
from sources.exceptions import Throttled
from sources.pathrules import InvalidRule
from sources.pathrules import Rule
from sources.pathrules import RuleSet
from sources.pathrules import normalize
from sources.pathrules import trashed_paths

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator
    from pathlib import Path

    from sources.models import SourceDrive
    from sources.services import RuleSpec

#: Upper bound of files listed for one preview.
PREVIEW_MAX_FILES = 50_000
#: Number of sample paths returned per group.
PREVIEW_SAMPLES = 25
#: A listing that took at least this long (seconds) is reused by the next
#: previews of the same drive ...
LISTING_CACHE_MIN_SECONDS = 5.0
#: ... for this long (seconds).
LISTING_CACHE_TTL = 600
#: How long a preview waits for another preview listing the same drive.
LISTING_LOCK_WAIT = 240.0

logger = logging.getLogger("paperless.sources.preview")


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
        ruleset = RuleSet(
            rules,
            case_sensitive=drive.case_sensitive,
            trash_folder=drive.trash_folder,
            trashed=trashed_paths(drive),
        )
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
    #: The first sync is still running; only the files found so far count.
    partial: bool = False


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
    adapter.interactive = True
    try:
        return _evaluate(drive, adapter, compiled, limit=limit, samples=samples)
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            close()


def _evaluate(
    drive: SourceDrive,
    adapter,
    compiled: CompiledRules,
    *,
    limit: int,
    samples: int,
) -> Preview:
    result = Preview(limit=limit, rule_counts=[0] * len(compiled.rules))
    known = adapter.known_paths(limit=limit + 1)
    if known is not None:
        paths: Iterable[str] = known.paths
        result.partial = not known.complete
    else:
        paths = _listing(drive, adapter, limit + 1)
    for path in paths:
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


def _listing_key(drive: SourceDrive, limit: int) -> str:
    parts = (
        drive.adapter_type,
        str(drive.account.pk or ""),
        drive.external_id,
        drive.root_path or "/",
        str(limit),
    )
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:32]


def _listing(drive: SourceDrive, adapter, limit: int) -> Iterator[str]:
    """``adapter.list_paths(limit=limit)``, one listing per drive at a time."""
    folder = conf.state_dir() / "preview"
    folder.mkdir(parents=True, exist_ok=True)
    key = _listing_key(drive, limit)
    cached = folder / f"{key}.json"
    try:
        with FileLock(str(folder / f"{key}.lock"), timeout=LISTING_LOCK_WAIT):
            paths = _read_cached(cached)
            if paths is None:
                started = time.monotonic()
                paths = list(adapter.list_paths(limit=limit))
                if time.monotonic() - started >= LISTING_CACHE_MIN_SECONDS:
                    _write_cached(cached, paths)
    except Timeout as exc:
        msg = "Another preview is still listing this source"
        raise Throttled(30.0, msg) from exc
    _prune(folder)
    return iter(paths)


def _read_cached(path: Path) -> list[str] | None:
    try:
        if time.time() - path.stat().st_mtime > LISTING_CACHE_TTL:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _write_cached(path: Path, paths: list[str]) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(paths), encoding="utf-8")
        tmp.replace(path)
    except OSError:  # pragma: no cover - only a cache
        logger.debug("Could not cache the preview listing", exc_info=True)


def _prune(folder: Path) -> None:
    """Remove expired listings (they can hold many paths)."""
    now = time.time()
    for path in folder.glob("*.json"):
        try:
            if now - path.stat().st_mtime > LISTING_CACHE_TTL:
                path.unlink()
        except OSError:  # pragma: no cover - removed concurrently
            pass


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
