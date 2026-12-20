"""The OneDrive adapter passes the adapter contract suite (#28, #29)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

import pytest

from sources.testing.contract import AdapterContract
from sources.testing.contract import AdapterHarness
from sources_onedrive.adapter import OneDriveAdapter
from sources_onedrive.tests.conftest import memory_account
from sources_onedrive.tests.fakes import MemoryDrive

if TYPE_CHECKING:
    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock


class GraphHarness(AdapterHarness):
    """Changes a fake OneDrive the way a user would."""

    def __init__(
        self,
        fake: FakeAccount,
        drive: FakeGraphDrive,
        root_path: str = "/",
    ) -> None:
        self.fake_drive = drive
        self.prefix = "" if root_path == "/" else root_path.rstrip("/")
        self.adapter = OneDriveAdapter(
            MemoryDrive(
                account=memory_account(fake),
                external_id=drive.id,
                root_path=root_path,
                web_url=drive.web_url,
            ),
            sleep=lambda s: None,
        )

    def _p(self, path: str) -> str:
        return self.prefix + path

    def create(self, path: str, content: bytes) -> None:
        self.fake_drive.create(self._p(path), content)

    def modify(self, path: str, content: bytes) -> None:
        self.fake_drive.modify(self._p(path), content)

    def move(self, old: str, new: str) -> None:
        self.fake_drive.move(self._p(old), self._p(new))

    def delete(self, path: str) -> None:
        self.fake_drive.delete(self._p(path))

    def snapshot(self) -> Any:
        return self.fake_drive.files()


@pytest.fixture(autouse=True)
def _uploads_enabled(settings) -> None:
    settings.SOURCES_ONEDRIVE_UPLOAD = True


class TestOneDriveContract(AdapterContract):
    @pytest.fixture
    def harness(self, graph_httpx: GraphMock, graph_account: FakeAccount):
        harness = GraphHarness(graph_account, graph_account.drive)
        yield harness
        harness.adapter.close()


class TestOneDriveContractWithRootFolder(AdapterContract):
    """Same suite with a selected root folder inside the drive."""

    @pytest.fixture
    def harness(self, graph_httpx: GraphMock, graph_account: FakeAccount):
        graph_account.drive.create("/outside.pdf", b"not part of the source")
        graph_account.drive.create("/Documents/Other/x.pdf", b"also outside")
        harness = GraphHarness(
            graph_account,
            graph_account.drive,
            "/Documents/Selected",
        )
        yield harness
        harness.adapter.close()


class TestSharePointContract(AdapterContract):
    """A SharePoint document library of a business account, small pages."""

    @pytest.fixture
    def harness(self, graph_httpx: GraphMock, graph_business_account: FakeAccount):
        library = graph_httpx.sites[0].drives[0]
        library.page_size = 2
        harness = GraphHarness(graph_business_account, library)
        yield harness
        harness.adapter.close()
