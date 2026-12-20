"""Snapshots of a local folder, stored as gzip'ed JSON files.

A snapshot maps every file (source path) to its stable ID, inode, size,
mtime and hashes. The adapter cursor is the token of the snapshot file, so
the cursor in the DB stays small even for large folders. The last few
snapshots are kept so a cursor stays valid if the core did not persist the
newest one (e.g. after a crash).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import uuid
from dataclasses import asdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import os
    from pathlib import Path

KEEP = 3
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


@dataclass(slots=True)
class Entry:
    id: str
    dev: int
    ino: int
    size: int
    mtime_ns: int
    sha256: str
    qxh: str


class SnapshotStore:
    def __init__(self, base: Path, root_key: str) -> None:
        digest = hashlib.sha256(root_key.encode()).hexdigest()[:24]
        self.dir = base / "local" / digest

    def _file(self, token: str) -> Path:
        return self.dir / f"{token}.json.gz"

    def load(self, token: str | None) -> dict[str, Entry] | None:
        """Snapshot for ``token``, or ``None`` if the token is unknown/invalid."""
        if not token or not _TOKEN_RE.match(token):
            return None
        try:
            with gzip.open(self._file(token), "rt", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError, EOFError):
            return None
        return {path: Entry(**data) for path, data in raw.items()}

    def save(self, entries: dict[str, Entry]) -> str:
        self.dir.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        target = self._file(token)
        tmp = target.with_suffix(".part")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(
                {p: asdict(e) for p, e in entries.items()},
                f,
                separators=(",", ":"),
            )
        tmp.replace(target)
        self._prune(keep_token=token)
        return token

    def _prune(self, keep_token: str) -> None:
        # The new snapshot is always kept, even if the file system's
        # timestamps are too coarse to order it before the others.
        others = sorted(
            (
                p
                for p in self.dir.glob("*.json.gz")
                if not p.name.startswith(keep_token)
            ),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for old in others[KEEP - 1 :]:
            old.unlink(missing_ok=True)
        for part in self.dir.glob("*.part"):
            part.unlink(missing_ok=True)

    def tokens(self) -> list[str]:
        return (
            [p.name.split(".")[0] for p in self.dir.glob("*.json.gz")]
            if self.dir.is_dir()
            else []
        )


def file_id(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}"
