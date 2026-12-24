"""Small test doubles shared by the adapter tests."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from dataclasses import field
from typing import Any


class MemoryAccount:
    """Stands in for ``SourceAccount``: plain-dict credentials, no DB."""

    pk = None
    kind = "other"

    def __init__(self, credentials: dict[str, Any] | None = None) -> None:
        self._credentials = copy.deepcopy(credentials or {})
        self.saves = 0

    @property
    def credentials(self) -> dict[str, Any]:
        return copy.deepcopy(self._credentials)

    @credentials.setter
    def credentials(self, value: dict[str, Any]) -> None:
        self._credentials = copy.deepcopy(value)
        self.saves += 1


@dataclass
class MemoryDrive:
    """Stands in for ``SourceDrive``."""

    account: Any
    external_id: str
    root_path: str = "/"
    web_url: str = ""
    pk: int | None = None
    mode: str = "read_only"
    extra: dict[str, Any] = field(default_factory=dict)
