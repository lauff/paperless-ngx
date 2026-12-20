#!/usr/bin/env python3
"""List and check the fork's changes to upstream code.

Every change to an upstream file is marked with ``FORK(sources)`` and listed
in the table in ``_fork/UPSTREAM.md``. This script keeps both in sync:

    python _fork/tools/fork_changes.py list
    python _fork/tools/fork_changes.py check [--upstream upstream/main ...]

``check`` fails if

* the number of markers per file differs from the documented table, or
* (with ``--upstream``) a file outside the fork-owned paths differs from the
  upstream state the fork is based on but is missing from the table.

``--upstream`` may be given several times (e.g. a release tag and
``upstream/main``). The base is the newest merge base of ``HEAD`` with any of
them, i.e. the latest upstream commit already merged into the fork.

Only the standard library is used, so it runs before ``uv sync`` in CI.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

MARKER = "FORK(sources)"
DOC = Path("_fork/UPSTREAM.md")
TABLE_START = "<!-- fork-changes:start -->"
TABLE_END = "<!-- fork-changes:end -->"

#: Paths owned by the fork: changes there are not upstream changes.
FORK_OWNED = (
    "_fork/",
    "src/sources/",
    "src/sources_local/",
    "src/sources_onedrive/",
    "src/sources_windows_agent/",
    "src/paperless/settings/sources.py",
    "src-ui/src/app/sources/",
    "src-ui/src/locale/fork/",
    "src-ui/e2e/sources/",
    ".github/workflows/fork-",
    "docker/rootfs/etc/s6-overlay/s6-rc.d/svc-sources-",
    "docker/rootfs/etc/s6-overlay/s6-rc.d/user/contents.d/svc-sources-",
    "CLAUDE.md",
)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def is_fork_owned(path: str) -> bool:
    return any(path == p or path.startswith(p) for p in FORK_OWNED)


def find_markers(repo: Path) -> dict[str, list[tuple[int, str]]]:
    """Markers in upstream files (fork-owned paths are ignored)."""
    try:
        out = git(repo, "grep", "-n", "-F", MARKER, "--", ".")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:  # no matches
            return {}
        raise
    found: dict[str, list[tuple[int, str]]] = {}
    for line in out.splitlines():
        path, lineno, text = line.split(":", 2)
        if is_fork_owned(path):
            continue
        found.setdefault(path, []).append((int(lineno), text.strip()))
    return found


def parse_table(text: str) -> dict[str, int]:
    """``{path: marker count}`` from the table between the doc markers."""
    try:
        body = text.split(TABLE_START, 1)[1].split(TABLE_END, 1)[0]
    except IndexError:
        msg = f"{DOC} has no {TABLE_START} ... {TABLE_END} section"
        raise SystemExit(msg) from None
    table: dict[str, int] = {}
    for row in body.splitlines():
        m = re.match(r"^\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|", row)
        if m:
            table[m.group(1)] = int(m.group(2))
    return table


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def upstream_base(repo: Path, upstream: str | list[str]) -> str:
    """Newest merge base of HEAD with the given upstream ref(s).

    With several refs the merge bases usually lie on one line (a release on
    ``main`` is a merge of ``dev``); the descendant wins. If they diverged,
    the first ref's merge base is used.
    """
    refs = [upstream] if isinstance(upstream, str) else list(upstream)
    bases = [git(repo, "merge-base", ref, "HEAD").strip() for ref in refs]
    best = bases[0]
    for candidate in bases[1:]:
        if candidate != best and is_ancestor(repo, best, candidate):
            best = candidate
    return best


def changed_upstream_files(repo: Path, upstream: str | list[str]) -> list[str]:
    base = upstream_base(repo, upstream)
    out = git(repo, "diff", "--name-only", base, "HEAD")
    return sorted(p for p in out.splitlines() if p and not is_fork_owned(p))


def check(repo: Path, upstream: str | list[str] | None = None) -> list[str]:
    """Return a list of problems (empty = consistent)."""
    problems: list[str] = []
    table = parse_table((repo / DOC).read_text(encoding="utf-8"))
    markers = Counter({path: len(lines) for path, lines in find_markers(repo).items()})
    for path in sorted(set(table) | set(markers)):
        documented = table.get(path)
        actual = markers.get(path, 0)
        if documented is None:
            problems.append(f"{path}: {actual} marker(s) but not listed in {DOC}")
        elif documented != actual:
            problems.append(
                f"{path}: {DOC} lists {documented} marker(s), found {actual}",
            )
    if upstream:
        label = upstream if isinstance(upstream, str) else ", ".join(upstream)
        for path in changed_upstream_files(repo, upstream):
            if path not in table:
                problems.append(
                    f"{path}: differs from {label} but is not listed in {DOC}",
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list all FORK(sources) markers in upstream files")
    check_p = sub.add_parser("check", help="check markers against _fork/UPSTREAM.md")
    check_p.add_argument(
        "--upstream",
        action="append",
        help="also compare against upstream; repeatable, e.g. upstream/main",
    )
    args = parser.parse_args(argv)
    repo = args.repo.resolve()

    out, err = sys.stdout, sys.stderr
    if args.command == "list":
        for path, lines in sorted(find_markers(repo).items()):
            out.write(f"{path} ({len(lines)})\n")
            for lineno, text in lines:
                out.write(f"  {lineno}: {text}\n")
        return 0

    problems = check(repo, args.upstream)
    for problem in problems:
        err.write(f"ERROR: {problem}\n")
    if not problems:
        out.write("Fork changes are consistent with _fork/UPSTREAM.md\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
