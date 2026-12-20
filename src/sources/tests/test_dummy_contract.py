"""The dummy adapter passes the contract suite (also with tiny pages)."""

from __future__ import annotations

from typing import Any

import pytest

from sources.testing.contract import AdapterContract
from sources.testing.contract import AdapterHarness
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.dummy import DummyDrive


class DummyHarness(AdapterHarness):
    def __init__(self, page_size: int = 1000) -> None:
        self.backend = DummyBackend(page_size=page_size)
        self.adapter = DummyAdapter(DummyDrive(self.backend))

    def create(self, path: str, content: bytes) -> None:
        self.backend.create(path, content)

    def modify(self, path: str, content: bytes) -> None:
        self.backend.modify(path, content)

    def move(self, old: str, new: str) -> None:
        self.backend.move(old, new)

    def delete(self, path: str) -> None:
        self.backend.delete(path)

    def snapshot(self) -> Any:
        return self.backend.snapshot()


class TestDummyAdapterContract(AdapterContract):
    @pytest.fixture
    def harness(self) -> AdapterHarness:
        return DummyHarness()


class TestDummyAdapterContractPaged(AdapterContract):
    """Same suite with one event per page, to exercise ``has_more``."""

    @pytest.fixture
    def harness(self) -> AdapterHarness:
        return DummyHarness(page_size=1)
