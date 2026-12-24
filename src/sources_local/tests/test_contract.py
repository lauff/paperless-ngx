"""The local folder adapter passes the adapter contract suite."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING
from typing import Any

import pytest

from sources.testing.contract import AdapterContract
from sources.testing.contract import AdapterHarness
from sources_local.adapter import LocalFolderAdapter
from sources_local.tests.conftest import FakeDrive

if TYPE_CHECKING:
    from pathlib import Path


class LocalHarness(AdapterHarness):
    def __init__(self, root: Path, root_path: str = "/") -> None:
        self.mount = root
        self.base = root / root_path.lstrip("/")
        self.base.mkdir(parents=True, exist_ok=True)
        self.adapter = LocalFolderAdapter(
            FakeDrive(str(root), root_path, mode="upload_only"),
        )

    def _p(self, path: str) -> Path:
        return self.base / path.lstrip("/")

    def create(self, path: str, content: bytes) -> None:
        target = self._p(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def modify(self, path: str, content: bytes) -> None:
        self._p(path).write_bytes(content)

    def move(self, old: str, new: str) -> None:
        target = self._p(new)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._p(old).rename(target)

    def delete(self, path: str) -> None:
        self._p(path).unlink()

    def snapshot(self) -> Any:
        return {
            p.relative_to(self.mount).as_posix(): hashlib.sha256(
                p.read_bytes(),
            ).hexdigest()
            for p in self.mount.rglob("*")
            if p.is_file()
        }


class TestLocalAdapterContract(AdapterContract):
    @pytest.fixture
    def harness(self, root: Path) -> AdapterHarness:
        return LocalHarness(root)


class TestLocalAdapterContractWithRootFolder(AdapterContract):
    """Same suite with a selected root folder inside the mount."""

    @pytest.fixture
    def harness(self, root: Path) -> AdapterHarness:
        (root / "outside.pdf").write_bytes(b"not part of the source")
        return LocalHarness(root, "/Documents/Selected")
