"""Renaming, moving and deleting files on a PC through the queue of the core
(#192, #194)."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest

from documents.file_moves import defer_file_moves
from documents.models import Document
from documents.tasks import consume_file
from sources import fileops
from sources import tasks
from sources.models import DeletedFile
from sources.models import FileOperation
from sources.testing.cloud import Cloud
from sources_windows_agent import protocol
from sources_windows_agent.testing import harness

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings

    from sources.models import SourceDrive
    from sources_windows_agent.testing.sim_agent import SimAgent
    from sources_windows_agent.testing.sim_agent import SimShare

Status = FileOperation.Status
Place = DeletedFile.Place


class _Folder:
    """The folder on the PC in the shape ``Cloud`` needs."""

    def __init__(self, root: Path, drive: SourceDrive) -> None:
        self.root = root
        self.drive = drive
        self.files: dict[str, Any] = {}

    def create(self, path: str, content: bytes) -> str:
        target = self.root / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        item = self.drive.get_adapter().stat_path(path)
        self.files[item.external_id] = item
        return item.external_id

    @staticmethod
    def item(item: Any) -> Any:
        return item


class Pc(Cloud):
    def __init__(self, drive: SourceDrive, root: Path) -> None:
        # Transactions are real here (transactional_db), so each step runs
        # like a request or a task.
        self.capture = lambda **_: defer_file_moves()
        self.drive = drive
        self.root = root
        self._folder = _Folder(root, drive)

    @property
    def backend(self) -> Any:
        return self._folder

    @property
    def contents(self) -> dict[str, bytes]:
        return {
            "/" + p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file()
        }


@pytest.fixture
def online(connect, sim_share: SimShare, enabled) -> SimAgent:
    return connect([sim_share])


@pytest.fixture(autouse=True)
def _queue(agent_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """The test runs the queue, nothing happens in the background."""
    agent_settings.SOURCES_ENABLED = True
    agent_settings.SOURCES_UPLOAD_DEFAULT_PATH = ""
    monkeypatch.setattr(fileops, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(fileops, "request_dispatch", lambda: None)
    for task, method in (
        (tasks.run_file_operations, "apply_async"),
        (tasks.sync_drive, "apply_async"),
        (tasks.sync_drive, "delay"),
        (tasks.update_index, "delay"),
        (tasks.trash_document, "delay"),
        (consume_file, "apply_async"),
    ):
        monkeypatch.setattr(task, method, mock.Mock())


@pytest.fixture
def pc(_queue: None, online: SimAgent, sim_share: SimShare, enabled, share_root) -> Pc:
    sim_share.mode = "move_rename"
    harness.run(online.shares_changed())
    harness.run(online.settle())
    enabled.refresh_from_db()
    return Pc(enabled, share_root)


def assert_same_document(pc: Pc, document: Document, path: str) -> None:
    """The next sync finds nothing new and nothing gone."""
    pc.sync()
    assert Document.global_objects.count() == 1
    document.refresh_from_db()
    assert document.deleted_at is None
    location = pc.location(document)
    assert (location.path, location.status) == (path, "present")


def test_title_renames_the_file(pc: Pc) -> None:
    document = pc.indexed("/Letters/scan 1.pdf")
    pc.sync()
    pc.change(document, title="Contract: 2026")
    pc.work()
    assert pc.operation(document).status == Status.DONE
    assert pc.contents == {"/Letters/Contract- 2026.pdf": b"content"}
    assert_same_document(pc, document, "/Letters/Contract- 2026.pdf")


def test_storage_path_moves_the_file(pc: Pc) -> None:
    document = pc.indexed("/a.pdf", title="bill")
    pc.sync()
    pc.change(document, storage_path=pc.storage_path("Archive/2026/{{ title }}"))
    pc.work()
    assert pc.contents == {"/Archive/2026/bill.pdf": b"content"}
    assert_same_document(pc, document, "/Archive/2026/bill.pdf")


def test_taken_name_gets_a_number(pc: Pc) -> None:
    document = pc.indexed("/a.pdf")
    (pc.root / "b.pdf").write_bytes(b"other")
    pc.change(document, title="b")
    pc.work()
    assert pc.contents == {"/b.pdf": b"other", "/b (PPL-1).pdf": b"content"}


@pytest.mark.parametrize("code", [protocol.LOCKED, protocol.BUSY])
def test_open_file_is_tried_again(pc: Pc, online: SimAgent, code: str) -> None:
    document = pc.indexed("/a.pdf")
    pc.change(document, title="b")
    online.fail_next_change = code
    pc.work(raise_errors=False)
    assert pc.operation(document).status != Status.IDLE
    assert pc.contents == {"/a.pdf": b"content"}
    pc.wake_up()
    pc.work()
    assert pc.contents == {"/b.pdf": b"content"}


def test_waits_for_the_pc(pc: Pc, online: SimAgent, connect, sim_share) -> None:
    document = pc.indexed("/a.pdf")
    harness.run(online.stop())
    pc.change(document, title="b")
    pc.work(raise_errors=False)
    assert pc.contents == {"/a.pdf": b"content"}
    connect([sim_share])
    pc.wake_up()
    pc.work()
    assert pc.contents == {"/b.pdf": b"content"}


def test_connection_lost_after_the_move(pc: Pc, online: SimAgent) -> None:
    """The answer never arrives: the file is recognized at its new place."""
    document = pc.indexed("/a.pdf")
    pc.change(document, title="b")
    reply = online.reply

    async def lose_move_result(
        request: dict[str, Any],
        type_: str,
        body: dict[str, Any],
    ) -> None:
        if type_ != protocol.MOVE_RESULT:
            await reply(request, type_, body)

    online.reply = lose_move_result
    with mock.patch("sources_windows_agent.conf.request_timeout", return_value=0.5):
        pc.work(raise_errors=False)
    assert pc.contents == {"/b.pdf": b"content"}
    pc.wake_up()
    pc.work()
    assert pc.contents == {"/b.pdf": b"content"}
    assert_same_document(pc, document, "/b.pdf")


@pytest.mark.parametrize("mode", ["read_only", "upload_only"])
def test_lower_modes_rename_nothing(
    pc: Pc,
    online: SimAgent,
    sim_share: SimShare,
    mode: str,
) -> None:
    document = pc.indexed("/a.pdf")
    sim_share.mode = mode
    harness.run(online.shares_changed())
    harness.run(online.settle())
    pc.drive.refresh_from_db()
    pc.change(document, title="b")
    pc.work()
    assert pc.contents == {"/a.pdf": b"content"}


def test_upload_picks_a_free_name(
    pc: Pc,
    settings: Settings,
    tmp_path: Path,
) -> None:
    settings.ORIGINALS_DIR = tmp_path / "originals"
    (pc.root / "scan.pdf").write_bytes(b"other")
    stored = settings.ORIGINALS_DIR / "scan.pdf"
    document = pc.stored(
        stored,
        title="scan",
        storage_path=pc.storage_path("{{ title }}"),
    )
    pc.work()
    assert pc.contents == {"/scan.pdf": b"other", "/scan (PPL-1).pdf": b"content"}
    location = pc.location(document)
    assert location.path == "/scan (PPL-1).pdf"
    assert location.sha256 == hashlib.sha256(b"content").hexdigest()
    assert pc.operation(document).status == Status.DONE


@pytest.fixture(params=["recycle_bin", "trash_folder"])
def deleting(
    request: pytest.FixtureRequest,
    pc: Pc,
    online: SimAgent,
    sim_share: SimShare,
    tmp_path: Path,
) -> Pc:
    sim_share.mode = "move_rename_delete"
    if request.param == "trash_folder":
        sim_share.recycle_bin = False
        online.trash_folder = tmp_path / "trash"
        online.trash_volume = "E"
    harness.run(online.shares_changed())
    harness.run(online.settle())
    pc.drive.refresh_from_db()
    pc.expected_place = request.param
    return pc


def test_delete_and_restore(deleting: Pc) -> None:
    document = deleting.indexed("/Bills/a.pdf")
    deleting.sync()
    deleting.delete(document)
    deleting.work()
    assert deleting.contents == {}
    assert deleting.deleted_file(document).place == deleting.expected_place
    deleting.sync()
    assert Document.global_objects.get().deleted_at is not None

    deleting.restore(document)
    deleting.work()
    assert deleting.contents == {"/Bills/a.pdf": b"content"}
    assert deleting.deleted_file(document) is None
    assert_same_document(deleting, document, "/Bills/a.pdf")


def test_empty_trash(deleting: Pc, online: SimAgent) -> None:
    document = deleting.indexed("/a.pdf")
    deleting.delete(document)
    deleting.work()
    deleting.empty_trash(document)
    deleting.work()
    if deleting.expected_place == Place.RECYCLE_BIN:
        assert len(online.recycle_bin) == 1  # Windows decides
    else:
        assert not [p for p in online.trash_folder.rglob("*") if p.is_file()]
    deleting.sync()
    assert not Document.global_objects.exists()


@pytest.mark.parametrize("lost", [protocol.DELETE_RESULT, protocol.RESTORE_RESULT])
def test_connection_lost_while_deleting(
    deleting: Pc,
    online: SimAgent,
    lost: str,
) -> None:
    """The answer never arrives: the file is found where it is now."""
    document = deleting.indexed("/a.pdf")
    deleting.sync()
    reply = online.reply
    done: list[str] = []

    async def lose_first(
        request: dict[str, Any],
        type_: str,
        body: dict[str, Any],
    ) -> None:
        if type_ == lost and not done:
            done.append(type_)
        else:
            await reply(request, type_, body)

    online.reply = lose_first
    deleting.delete(document)
    with mock.patch("sources_windows_agent.conf.request_timeout", return_value=0.5):
        deleting.work(raise_errors=False)
        deleting.wake_up()
        deleting.work()
        assert deleting.deleted_file(document).place == deleting.expected_place
        assert deleting.contents == {}
        deleting.restore(document)
        deleting.work(raise_errors=False)
        deleting.wake_up()
        deleting.work()
    assert done == [lost]
    assert deleting.contents == {"/a.pdf": b"content"}
    assert_same_document(deleting, document, "/a.pdf")


def test_deleted_while_the_pc_is_off(
    deleting: Pc,
    online: SimAgent,
    connect,
    sim_share: SimShare,
) -> None:
    document = deleting.indexed("/a.pdf")
    harness.run(online.stop())
    deleting.delete(document)
    deleting.work(raise_errors=False)
    assert deleting.contents == {"/a.pdf": b"content"}
    connect([sim_share], trash_folder=online.trash_folder)
    deleting.wake_up()
    deleting.work()
    assert deleting.contents == {}
