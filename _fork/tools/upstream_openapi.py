#!/usr/bin/env python3
"""Generate the upstream OpenAPI baseline the fork's schema is compared with.

The fork may only *add* to the REST API (mobile apps, paperless-ai and
paperless-gpt must keep working). ``src/sources/tests/test_api_compat.py``
compares the fork's schema with the schema of the upstream release it is based
on, stored in ``_fork/openapi/upstream.json``. Regenerate that file whenever an
upstream release is merged (see ``_fork/UPSTREAM.md``):

    uv run python _fork/tools/upstream_openapi.py v3.6.2

The ref is checked out into a temporary git worktree and its schema is
generated with the current virtual environment, using the same environment as
the test suite (``[tool.pytest_env]`` in ``pyproject.toml``).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "_fork" / "openapi" / "upstream.json"

GENERATE = """
import json, sys
import django
django.setup()
from drf_spectacular.generators import SchemaGenerator
schema = SchemaGenerator().get_schema(request=None, public=True)
json.dump(schema, sys.stdout, default=str)
"""


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_env(data_dir: Path) -> dict[str, str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    env = dict(os.environ)
    env.update(pyproject["tool"]["pytest_env"])
    env.update(
        {
            "DJANGO_SETTINGS_MODULE": "paperless.settings",
            "PAPERLESS_DATA_DIR": str(data_dir / "data"),
            "PAPERLESS_MEDIA_ROOT": str(data_dir / "media"),
            "PAPERLESS_CONSUMPTION_DIR": str(data_dir / "consume"),
        },
    )
    return env


def generate(ref: str) -> dict:
    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    with tempfile.TemporaryDirectory(prefix="upstream-openapi-") as tmp:
        worktree = Path(tmp) / "src-tree"
        git("worktree", "add", "--detach", str(worktree), commit)
        try:
            result = subprocess.run(
                [sys.executable, "-c", GENERATE],
                cwd=worktree / "src",
                env=test_env(Path(tmp)),
                check=True,
                capture_output=True,
                text=True,
            )
        finally:
            git("worktree", "remove", "--force", str(worktree))
    schema = json.loads(result.stdout)
    schema["x-fork-baseline"] = {"ref": ref, "commit": commit}
    return schema


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ref", help="upstream release tag or commit, e.g. v3.6.2")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    schema = generate(args.ref)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(schema, indent=1, sort_keys=True) + "\n")
    commit = schema["x-fork-baseline"]["commit"]
    sys.stdout.write(f"wrote {args.output} ({args.ref} = {commit})\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
