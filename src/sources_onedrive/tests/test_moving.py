"""Moving and deleting files through Microsoft Graph (#191)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from sources.adapters import Removal
from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import RestoreByHand
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources_onedrive.adapter import OneDriveAdapter
from sources_onedrive.tests.conftest import memory_account
from sources_onedrive.tests.fakes import MemoryDrive

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock


@pytest.fixture
def drive(graph_account: FakeAccount) -> FakeGraphDrive:
    return graph_account.drive


@pytest.fixture
def adapter(
    graph_httpx: GraphMock,
    graph_account: FakeAccount,
) -> Iterator[OneDriveAdapter]:
    adapter = OneDriveAdapter(
        MemoryDrive(
            account=memory_account(graph_account, write=True),
            external_id=graph_account.drive.id,
            mode="move_rename",
        ),
        sleep=lambda s: None,
    )
    yield adapter
    adapter.close()


def test_move_is_one_request_with_the_etag(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    drive.create("/A/a.pdf", b"a")
    drive.ensure_folder("/B")
    item = adapter.stat_path("/A/a.pdf")
    graph_httpx.requests.clear()
    adapter.move(item, "/B", "b.pdf")
    changes = [r for r in graph_httpx.requests if r.method != "GET"]
    assert [r.method for r in changes] == ["PATCH"]
    assert changes[0].headers["If-Match"] == item.etag
    assert json.loads(changes[0].content) == {
        "name": "b.pdf",
        "@microsoft.graph.conflictBehavior": "fail",
        "parentReference": {"id": drive.find("/B").id},
    }


def test_rename_does_not_look_up_the_folder(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    drive.create("/A/a.pdf", b"a")
    item = adapter.stat_path("/A/a.pdf")
    graph_httpx.requests.clear()
    adapter.move(item, "/A", "b.pdf")
    assert [r.method for r in graph_httpx.requests] == ["PATCH"]


def test_locked_file(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    item_id = drive.create("/a.pdf", b"a")
    graph_httpx.locked.add(item_id)
    item = adapter.stat_path("/a.pdf")
    with pytest.raises(FileLocked):
        adapter.move(item, "/New/Folder", "a.pdf")
    with pytest.raises(FileLocked):
        adapter.delete(item)
    assert drive.files() == {"/a.pdf": b"a"}
    assert drive.find("/New") is None, "new folders are removed again"


def test_new_folder_used_by_somebody_else_stays(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    drive.create("/a.pdf", b"a")
    item = adapter.stat_path("/a.pdf")

    def meanwhile(request, response):
        if request.method == "PATCH":
            drive.create("/New/theirs.pdf", b"b")
        return response

    graph_httpx.hooks.append(meanwhile)
    graph_httpx.inject(412, match=lambda r: r.method == "PATCH")
    with pytest.raises(FileChanged):
        adapter.move(item, "/New", "a.pdf")
    assert drive.files() == {"/a.pdf": b"a", "/New/theirs.pdf": b"b"}


def test_folder_created_by_somebody_else_meanwhile(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    drive.create("/a.pdf", b"a")
    item = adapter.stat_path("/a.pdf")

    def meanwhile(request, response):
        if request.method == "POST" and response.status_code == 409:
            drive.ensure_folder("/New")
        return response

    graph_httpx.hooks.append(meanwhile)
    graph_httpx.inject(409, match=lambda r: r.method == "POST")
    assert adapter.move(item, "/New", "a.pdf").path == "/New/a.pdf"


def test_file_in_the_place_of_the_folder(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
) -> None:
    drive.create("/a.pdf", b"a")
    drive.create("/B", b"not a folder")
    with pytest.raises(OperationRefused, match="in the place of the folder"):
        adapter.move(adapter.stat_path("/a.pdf"), "/B/C", "a.pdf")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, OperationRefused),
        (403, OperationRefused),
        (507, SourceUnavailable),
        (429, Throttled),
    ],
)
def test_errors(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
    status: int,
    error: type[Exception],
) -> None:
    drive.create("/a.pdf", b"a")
    item = adapter.stat_path("/a.pdf")
    graph_httpx.inject(status, times=100, match=lambda r: r.method == "PATCH")
    with pytest.raises(error):
        adapter.move(item, "/", "b.pdf")
    assert drive.files() == {"/a.pdf": b"a"}


def test_delete_goes_to_the_recycle_bin(
    adapter: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    drive.create("/a.pdf", b"a")
    adapter.delete(adapter.stat_path("/a.pdf"))
    assert drive.files() == {}
    assert [item.name for item in graph_httpx.recycled] == ["a.pdf"]


def test_without_write_permission(
    graph_httpx: GraphMock,
    graph_account: FakeAccount,
    drive: FakeGraphDrive,
) -> None:
    drive.create("/a.pdf", b"a")
    adapter = OneDriveAdapter(
        MemoryDrive(
            account=memory_account(graph_account),
            external_id=drive.id,
            mode="move_rename",
        ),
        sleep=lambda s: None,
    )
    with pytest.raises(OperationRefused, match="Sign in"):
        adapter.move(adapter.stat_path("/a.pdf"), "/", "b.pdf")
    adapter.close()


@pytest.fixture
def deleting(adapter: OneDriveAdapter) -> OneDriveAdapter:
    adapter.drive.mode = "move_rename_delete"
    return adapter


def test_restore_from_the_recycle_bin(
    deleting: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    deleting.drive.account.kind = "personal"
    drive.create("/A/a.pdf", b"a")
    item = deleting.stat_path("/A/a.pdf")
    removed = deleting.delete(item, reason=Removal.DOCUMENT)
    assert (removed.place, removed.external_id) == ("recycle_bin", item.external_id)
    graph_httpx.requests.clear()
    restored = deleting.restore(removed, "/New", "b.pdf")
    assert (restored.path, restored.external_id) == ("/New/b.pdf", item.external_id)
    [request] = [r for r in graph_httpx.requests if r.url.path.endswith("/restore")]
    assert request.method == "POST"
    assert request.url.path == f"/v1.0/me/drive/items/{item.external_id}/restore"
    assert json.loads(request.content) == {
        "parentReference": {"id": drive.find("/New").id},
        "name": "b.pdf",
    }


def test_restore_never_replaces(
    deleting: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    deleting.drive.account.kind = "personal"
    drive.create("/A/a.pdf", b"a")
    removed = deleting.delete(deleting.stat_path("/A/a.pdf"), reason=Removal.DOCUMENT)
    drive.create("/A/a.pdf", b"another")
    graph_httpx.requests.clear()
    with pytest.raises(NameTaken):
        deleting.restore(removed, "/A", "a.pdf")
    assert {r.method for r in graph_httpx.requests} == {"GET"}


def test_business_files_are_restored_by_hand(
    deleting: OneDriveAdapter,
    drive: FakeGraphDrive,
    graph_httpx: GraphMock,
) -> None:
    deleting.drive.account.kind = "business"
    drive.create("/A/a.pdf", b"a")
    removed = deleting.delete(deleting.stat_path("/A/a.pdf"), reason=Removal.DOCUMENT)
    graph_httpx.requests.clear()
    with pytest.raises(RestoreByHand):
        deleting.restore(removed, "/A", "a.pdf")
    assert graph_httpx.requests == []


def test_never_empties_the_recycle_bin(
    deleting: OneDriveAdapter,
    drive: FakeGraphDrive,
) -> None:
    drive.create("/A/a.pdf", b"a")
    removed = deleting.delete(deleting.stat_path("/A/a.pdf"), reason=Removal.DOCUMENT)
    with pytest.raises(OperationRefused):
        deleting.purge(removed)
