from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from sources.testing.row_locks import row_lock_guard  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings


@dataclass
class FakeDrive:
    external_id: str
    root_path: str = "/"
    mode: str = "read_only"
    trash_folder: str = ""


@pytest.fixture(autouse=True)
def _sources_dirs(settings: Settings, tmp_path: Path) -> None:
    settings.DATA_DIR = tmp_path / "data"
    settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "mount"
    folder.mkdir()
    return folder
