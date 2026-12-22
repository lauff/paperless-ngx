#!/usr/bin/env python3
"""Build the German translation of the fork's UI strings.

Upstream translations come from Crowdin (``src-ui/src/locale/messages.*.xlf``)
and are never edited in the fork. Fork strings use explicit IDs
``@@sources.*``; their German texts live in
``src-ui/src/locale/fork/de_DE.json`` and are compiled into
``src-ui/src/locale/fork/messages.de_DE.xlf``, which ``angular.json`` loads
in addition to the upstream file for ``de-DE``.

Strings of changes that are offered to upstream have no explicit ID. They are
listed in the JSON by the numeric ID Angular generates (see the extracted
file), until upstream's own translation covers them; ``check`` then reports
them so they can be removed.

In the JSON, placeholders are written as ``{ID}`` (e.g. ``{INTERPOLATION}``,
``{name}``) and ``<code>``/``</code>`` stand for the code tags.

Usage (after changing UI strings)::

    cd src-ui && npx ng extract-i18n --output-path /tmp/i18n && cd ..
    python3 _fork/tools/fork_i18n.py build /tmp/i18n/messages.xlf
    python3 _fork/tools/fork_i18n.py check /tmp/i18n/messages.xlf

``check`` fails if a fork string has no German text or the texts use
placeholders the source does not have. Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection

ROOT = Path(__file__).resolve().parents[2]
TRANSLATIONS = ROOT / "src-ui/src/locale/fork/de_DE.json"
OUTPUT = ROOT / "src-ui/src/locale/fork/messages.de_DE.xlf"
UPSTREAM = ROOT / "src-ui/src/locale/messages.de_DE.xlf"
PREFIX = "sources."

UNIT_RE = re.compile(
    r'<trans-unit id="(?P<id>[^"]+)"[^>]*>\s*<source>(?P<source>.*?)</source>',
    re.S,
)
X_RE = re.compile(r'<x id="(?P<id>[^"]+)"[^>]*/>')
TOKEN_RE = re.compile(r"\{(?P<id>[A-Za-z0-9_]+)\}|<code>|</code>")


def fork_units(extracted: Path, extra: Collection[str] = ()) -> dict[str, str]:
    return fork_units_from_text(extracted.read_text(encoding="utf-8"), extra)


def fork_units_from_text(text: str, extra: Collection[str] = ()) -> dict[str, str]:
    """Units with a fork ID, plus those whose generated ID is in ``extra``."""
    return {
        m["id"]: m["source"]
        for m in UNIT_RE.finditer(text)
        if m["id"].startswith(PREFIX) or m["id"] in extra
    }


def escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def to_target(unit_id: str, german: str, source: str) -> str:
    """Translate ``{ID}``/``<code>`` tokens into the source's ``<x>`` tags."""
    elements = {m["id"]: m[0] for m in X_RE.finditer(source)}
    out: list[str] = []
    pos = 0
    for m in TOKEN_RE.finditer(german):
        out.append(escape(german[pos : m.start()]))
        token = m[0]
        key = (
            "START_TAG_CODE"
            if token == "<code>"
            else "CLOSE_TAG_CODE"
            if token == "</code>"
            else m["id"]
        )
        if key not in elements:
            msg = f"{unit_id}: placeholder {token!r} is not in the source"
            raise ValueError(msg)
        out.append(elements[key])
        pos = m.end()
    out.append(escape(german[pos:]))
    target = "".join(out)
    missing = set(elements) - set(X_RE.findall(target))
    if missing:
        msg = f"{unit_id}: placeholders {sorted(missing)} missing in translation"
        raise ValueError(msg)
    return target


def build(units: dict[str, str], translations: dict[str, str]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8" ?>',
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">',
        '  <file source-language="en-US" target-language="de-DE" datatype="plaintext" original="ng2.template">',
        "    <body>",
    ]
    for unit_id in sorted(units):
        if unit_id not in translations:
            continue
        target = to_target(unit_id, translations[unit_id], units[unit_id])
        lines += [
            f'      <trans-unit id="{unit_id}" datatype="html">',
            f"        <source>{units[unit_id]}</source>",
            f'        <target state="translated">{target}</target>',
            "      </trans-unit>",
        ]
    lines += ["    </body>", "  </file>", "</xliff>", ""]
    return "\n".join(lines)


def check(units: dict[str, str], translations: dict[str, str]) -> list[str]:
    problems = [
        f"missing German text: {i}" for i in sorted(units) if i not in translations
    ]
    problems += [
        f"unused German text: {i}" for i in sorted(translations) if i not in units
    ]
    if UPSTREAM.exists():
        upstream = {
            m["id"] for m in UNIT_RE.finditer(UPSTREAM.read_text(encoding="utf-8"))
        }
        problems += [
            f"upstream has this string now, remove it: {i}"
            for i in sorted(upstream & set(translations))
        ]
    for unit_id in sorted(set(units) & set(translations)):
        try:
            to_target(unit_id, translations[unit_id], units[unit_id])
        except ValueError as exc:
            problems.append(str(exc))
    if problems:
        return problems
    if OUTPUT.exists():
        if OUTPUT.read_text(encoding="utf-8") != build(units, translations):
            problems.append(f"{OUTPUT.relative_to(ROOT)} is outdated, run build")
    else:
        problems.append(f"{OUTPUT.relative_to(ROOT)} is missing, run build")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["build", "check"])
    parser.add_argument(
        "extracted",
        type=Path,
        help="messages.xlf from ng extract-i18n",
    )
    args = parser.parse_args(argv)
    translations = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
    units = fork_units(args.extracted, translations)
    if args.command == "build":
        OUTPUT.write_text(build(units, translations), encoding="utf-8")
        sys.stdout.write(f"Wrote {len(units)} units to {OUTPUT.relative_to(ROOT)}\n")
        return 0
    problems = check(units, translations)
    for problem in problems:
        sys.stderr.write(f"{problem}\n")
    if not problems:
        sys.stdout.write(f"{len(units)} fork strings translated\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
