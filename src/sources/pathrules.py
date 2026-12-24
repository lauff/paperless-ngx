"""Path rule engine: which files of a source are indexed.

Rules are gitignore-like glob expressions, documented with examples in
``_fork/PATH_RULES.md``. In short:

* ``*`` matches within one path segment, ``**`` across segments, ``?`` one
  character, ``{a,b}`` alternatives (nestable), ``[abc]`` / ``[!abc]``
  character classes.
* A leading ``/`` anchors the expression at the source root ("absolute");
  without it the expression matches at any depth ("relative").
* A trailing ``/`` matches folders only: the folder and everything below it.
  An expression without trailing ``/`` matches a file of that name *or* a
  folder of that name including everything below it.
* Native absolute paths (``/mnt/docs/Scans/**``, SharePoint URLs ...) are
  translated to source-root form by the drive's adapter on save.

Evaluation (:meth:`RuleSet.evaluate`): a file is a candidate if it matches any
include rule (no include rules = everything); it is dropped if it matches any
exclude rule. **Exclude always wins**, independent of order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from sources.adapters import normalize_path

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sources.models import PathRule
    from sources.models import SourceDrive

INCLUDE = "include"
EXCLUDE = "exclude"


class InvalidRule(ValueError):
    """The expression is syntactically invalid or lies outside the source."""


# --------------------------------------------------------------------------
# Glob -> regex
# --------------------------------------------------------------------------


def _translate(pattern: str) -> str:
    """Translate the body of a glob (no anchoring) into a regex fragment."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    brace_depth = 0
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**", i):
                # collapse runs of '*'
                j = i
                while j < n and pattern[j] == "*":
                    j += 1
                at_segment_start = i == 0 or pattern[i - 1] == "/"
                if j < n and pattern[j] == "/" and at_segment_start:
                    out.append("(?:[^/]*/)*")  # '**/' = zero or more folders
                    i = j + 1
                    continue
                out.append(".*")
                i = j
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                msg = f"Unclosed '[' in {pattern!r}"
                raise InvalidRule(msg)
            body = pattern[i + 1 : j]
            negate = body[:1] in {"!", "^"}
            if negate:
                body = body[1:]
            if "/" in body:
                msg = f"'/' is not allowed in a character class: {pattern!r}"
                raise InvalidRule(msg)
            # Escaped so that the database regex engines, too, read them
            # literally (#169), e.g. "[[:" in PostgreSQL or "&&" in ICU.
            body = re.sub(r"[\\\[\]&~|]", r"\\\g<0>", body)
            out.append(f"[^/{body}]" if negate else f"[{body}]")
            i = j
        elif c == "{":
            brace_depth += 1
            out.append("(?:")
        elif c == "}":
            if brace_depth == 0:
                msg = f"Unbalanced '}}' in {pattern!r}"
                raise InvalidRule(msg)
            brace_depth -= 1
            out.append(")")
        elif c == "," and brace_depth > 0:
            out.append("|")
        else:
            out.append(re.escape(c))
        i += 1
    if brace_depth:
        msg = f"Unclosed '{{' in {pattern!r}"
        raise InvalidRule(msg)
    return "".join(out)


def _body_regex(expression: str) -> str:
    """Regex for a normalized expression *without* the root/any-depth prefix."""
    folder_only = expression.endswith("/")
    body = expression.strip("/")
    if not expression.startswith("/"):
        # relative rules already match at any depth
        while body.startswith("**/"):
            body = body[3:]
    if body in {"", "**"}:
        return ".*"
    core = _translate(body)
    # folder-only: something must follow below the folder
    suffix = "/.*" if folder_only else "(?:/.*)?"
    return f"{core}{suffix}"


def glob_to_regex(expression: str) -> str:
    """Full regex for a *normalized* expression, matched against source paths."""
    body = _body_regex(expression)
    if expression.startswith("/") or body == ".*":
        return f"/{body}"
    return f"/(?:[^/]*/)*{body}"


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------

_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def _normalize_absolute(expression: str) -> str:
    folder_only = expression.endswith("/") and expression != "/"
    segments = [s for s in expression.split("/") if s not in {"", "."}]
    if ".." in segments:
        msg = f"'..' is not allowed in rules: {expression!r}"
        raise InvalidRule(msg)
    value = "/" + "/".join(segments)
    if folder_only and value != "/":
        value += "/"
    return value


def normalize(drive: SourceDrive | None, expression: str, adapter: Any = None) -> str:
    """Validate ``expression`` and return its normalized form.

    * whitespace is stripped, backslashes become ``/``;
    * native absolute paths are translated by the drive's adapter
      (``SourceAdapter.native_to_source_path``), paths outside the source
      are rejected;
    * absolute expressions are cleaned (``//``, ``./``), ``..`` is rejected;
    * the glob syntax is validated.

    Raises :class:`InvalidRule`.
    """
    value = expression.strip()
    if not value:
        msg = "Empty rule expression"
        raise InvalidRule(msg)
    if adapter is None and drive is not None:
        from sources.exceptions import UnknownAdapter

        try:
            adapter = drive.get_adapter()
        except UnknownAdapter:
            adapter = None
    if adapter is not None:
        try:
            native = adapter.native_to_source_path(value)
        except ValueError as exc:
            raise InvalidRule(str(exc)) from exc
        if native is not None:
            folder_only = value.endswith(("/", "\\"))
            try:
                value = normalize_path(native)
            except ValueError as exc:
                raise InvalidRule(str(exc)) from exc
            if folder_only and value != "/":
                value += "/"
    if _URL_RE.match(value):
        msg = f"This URL is not inside the source: {expression!r}"
        raise InvalidRule(msg)
    value = value.replace("\\", "/")
    if value.startswith("/"):
        value = _normalize_absolute(value)
    else:
        if value.startswith("./"):
            value = value[2:]
        if any(s == ".." for s in value.split("/")):
            msg = f"'..' is not allowed in rules: {expression!r}"
            raise InvalidRule(msg)
        value = re.sub(r"/{2,}", "/", value)
        if not value.strip("/"):
            msg = f"Empty rule expression: {expression!r}"
            raise InvalidRule(msg)
    # validate syntax
    re.compile(glob_to_regex(value))
    return value


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


def _is_canonical(path: str) -> bool:
    """Cheap check that ``path`` is already in ``normalize_path`` form."""
    return (
        path.startswith("/")
        and "\\" not in path
        and "//" not in path
        and "/./" not in path
        and "/../" not in path
        and not path.endswith(("/", "/.", "/.."))
    ) or path == "/"


@dataclass(frozen=True, slots=True)
class Rule:
    kind: str
    expression: str
    source: PathRule | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    included: bool
    rule: Rule | None

    def __bool__(self) -> bool:
        return self.included


class RuleSet:
    """Compiled rules of one drive. Compile once per sync run."""

    def __init__(
        self,
        rules: Iterable[Rule],
        *,
        case_sensitive: bool = False,
        trash_folder: str = "",
        trashed: Iterable[str] = (),
    ) -> None:
        """``trash_folder`` and the files ``trashed`` (in folders used before) are
        never indexed, whatever the rules say (#194)."""
        self.rules = list(rules)
        self._trash = f"{trash_folder.casefold()}/" if trash_folder else ""
        self._trashed = frozenset(trashed)
        flags = 0 if case_sensitive else re.IGNORECASE
        self.includes = [r for r in self.rules if r.kind == INCLUDE]
        self.excludes = [r for r in self.rules if r.kind == EXCLUDE]
        unknown = [r for r in self.rules if r.kind not in {INCLUDE, EXCLUDE}]
        if unknown:
            msg = f"Unknown rule kind {unknown[0].kind!r}"
            raise InvalidRule(msg)
        self._include_re = self._combine(self.includes, flags)
        self._exclude_re = self._combine(self.excludes, flags)

    @staticmethod
    def _combine(rules: list[Rule], flags: int) -> re.Pattern[str] | None:
        """One regex for all rules; the named group ``r<i>`` tells which matched.

        Absolute and relative rules are grouped so the any-depth prefix is
        evaluated once for all relative rules instead of once per rule.
        """
        if not rules:
            return None
        absolute: list[str] = []
        relative: list[str] = []
        for i, rule in enumerate(rules):
            body = _body_regex(rule.expression)
            target = (
                absolute
                if rule.expression.startswith("/") or body == ".*"
                else relative
            )
            target.append(f"(?P<r{i}>{body})")
        branches = []
        if absolute:
            branches.append("/(?:" + "|".join(absolute) + ")")
        if relative:
            branches.append("/(?:[^/]*/)*(?:" + "|".join(relative) + ")")
        return re.compile("(?:" + "|".join(branches) + r")\Z", flags | re.DOTALL)

    @classmethod
    def from_drive(cls, drive: SourceDrive) -> RuleSet:
        return cls(
            (Rule(r.kind, r.expression, r) for r in drive.path_rules.all()),
            case_sensitive=drive.case_sensitive,
            trash_folder=drive.trash_folder,
            trashed=trashed_paths(drive),
        )

    @classmethod
    def from_specs(
        cls,
        specs: Iterable[tuple[str, str]],
        *,
        case_sensitive: bool = False,
    ) -> RuleSet:
        """Build from ``(kind, expression)`` pairs (expressions are normalized)."""
        return cls(
            (Rule(kind, normalize(None, expr)) for kind, expr in specs),
            case_sensitive=case_sensitive,
        )

    @staticmethod
    def _first(
        regex: re.Pattern[str] | None,
        rules: list[Rule],
        path: str,
    ) -> Rule | None:
        if regex is None:
            return None
        match = regex.match(path)
        if match is None:
            return None
        return rules[int(match.lastgroup[1:])]  # type: ignore[index]

    def evaluate(self, path: str) -> Decision:
        """Decide whether the file at source path ``path`` is indexed."""
        if not _is_canonical(path):
            path = normalize_path(path)
        if self.in_trash(path):
            return Decision(included=False, rule=None)
        include = None
        if self._include_re is not None:
            include = self._first(self._include_re, self.includes, path)
            if include is None:
                return Decision(included=False, rule=None)
        exclude = self._first(self._exclude_re, self.excludes, path)
        if exclude is not None:
            return Decision(included=False, rule=exclude)
        return Decision(included=True, rule=include)

    def in_trash(self, path: str) -> bool:
        """Whether this is a file that paperless moved to its trash folder."""
        return path in self._trashed or bool(
            self._trash and path.casefold().startswith(self._trash),
        )

    def is_included(self, path: str) -> bool:
        return self.evaluate(path).included


def trashed_paths(drive: SourceDrive) -> list[str]:
    """Files in trash folders that ``drive`` used before."""
    from sources.deletion import known_in_trash

    current = f"{drive.trash_folder}/"
    return [
        path
        for path in known_in_trash(drive)
        if path and not (drive.trash_folder and path.startswith(current))
    ]


def evaluate(drive: SourceDrive, path: str) -> Decision:
    """Convenience: evaluate one path against the drive's stored rules.

    For many paths build a :class:`RuleSet` once instead.
    """
    return RuleSet.from_drive(drive).evaluate(path)
