"""``WindowsAgentAdapter`` against the simulated agent (#86, #88, #92)."""

from __future__ import annotations

import hashlib
import os
import time
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest

from sources.adapters import ChangeType
from sources.adapters import Removal
from sources.adapters import RemovedFile
from sources.adapters import RemovedTo
from sources.adapters import SourceItem
from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.exceptions import PreviewNotSupported
from sources.exceptions import RestoreByHand
from sources.exceptions import SourceOffline
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UploadNotSupported
from sources.testing.contract import AdapterContract
from sources.testing.contract import AdapterHarness
from sources.testing.contract import drain
from sources_windows_agent import adapter as adapter_module
from sources_windows_agent import protocol
from sources_windows_agent import services
from sources_windows_agent.adapter import AgentOffline
from sources_windows_agent.adapter import WindowsAgentAdapter
from sources_windows_agent.adapter import to_event
from sources_windows_agent.adapter import to_item
from sources_windows_agent.testing import harness
from sources_windows_agent.testing.sim_agent import SimAgent
from sources_windows_agent.testing.sim_agent import SimShare

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("agent_settings")


def report_mode(agent: SimAgent, share: SimShare, drive: Any, mode: str) -> None:
    """The user selects another mode on the PC."""
    share.mode = mode
    harness.run(agent.shares_changed())
    harness.run(agent.settle())
    drive.refresh_from_db()


class AgentContractHarness(AdapterHarness):
    def __init__(self, root: Path, drive: Any, agent: SimAgent) -> None:
        self.root = root
        self.agent = agent
        self.adapter = WindowsAgentAdapter(drive)

    def _p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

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

    def set_mode(self, mode: str) -> None:
        (share,) = self.agent.shares.values()
        if share.mode is None:  # an agent without modes
            share.uploads_allowed = mode != "read_only"
            mode = None
        report_mode(self.agent, share, self.adapter.drive, mode)

    def snapshot(self) -> Any:
        return {
            p.relative_to(self.root).as_posix(): hashlib.sha256(
                p.read_bytes(),
            ).hexdigest()
            for p in self.root.rglob("*")
            if p.is_file()
        }


@pytest.fixture
def online(connect, sim_share: SimShare, enabled) -> SimAgent:
    return connect([sim_share])


@pytest.fixture
def adapter(enabled, online) -> WindowsAgentAdapter:
    return enabled.get_adapter()


class TestWindowsAgentContract(AdapterContract):
    @pytest.fixture
    def harness(self, share_root: Path, enabled, online) -> AdapterHarness:
        return AgentContractHarness(share_root, enabled, online)


class TestTrashFolderContract(TestWindowsAgentContract):
    """A drive without a recycle bin, with the trash folder of the PC (#194)."""

    @pytest.fixture
    def online(self, connect, sim_share: SimShare, enabled, tmp_path) -> SimAgent:
        sim_share.recycle_bin = False
        return connect([sim_share], trash_folder=tmp_path / "trash")


@pytest.mark.usefixtures("old_agent")
class TestOldAgentContract(TestWindowsAgentContract):
    """An agent that does not know modes yet (#192)."""


class TestChanges:
    def test_listing_is_paged(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        for i in range(7):
            (share_root / f"{i}.pdf").write_bytes(b"x")
        with mock.patch.object(adapter_module, "PAGE_SIZE", 3):
            batch = adapter.changes(None)
            assert batch.reset
            assert batch.has_more
            assert batch.cursor.startswith("list:")
            events, cursor, reset = drain(adapter, None)
        assert reset
        assert len(events) == 7
        assert cursor.startswith("j:")

    def test_continued_listing_is_marked_resumed(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        """The core stores list cursors between runs; continuing one must
        not look like a new listing (it would forget the earlier pages)."""
        for i in range(7):
            (share_root / f"{i}.pdf").write_bytes(b"x")
        with mock.patch.object(adapter_module, "PAGE_SIZE", 3):
            first = adapter.changes(None)
            assert not first.resumed
            second = adapter.changes(first.cursor)
            assert second.reset
            assert second.resumed
            last = adapter.changes(second.cursor)
            assert last.reset
            assert last.resumed
            assert not last.has_more

    def test_changes_are_paged(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        _, cursor, _ = drain(adapter, None)
        for i in range(5):
            (share_root / f"{i}.pdf").write_bytes(b"x")
        with mock.patch.object(adapter_module, "PAGE_SIZE", 2):
            first = adapter.changes(cursor)
            assert first.has_more
            assert len(first.events) == 2
            events, _, reset = drain(adapter, cursor)
        assert not reset
        assert len(events) == 5

    def test_truncated_journal_falls_back_to_listing(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        (share_root / "a.pdf").write_bytes(b"a")
        _, cursor, _ = drain(adapter, None)
        (share_root / "b.pdf").write_bytes(b"b")
        online.truncate_journal("s-docs")
        events, _, reset = drain(adapter, cursor)
        assert reset
        assert {e.item.path for e in events} == {"/a.pdf", "/b.pdf"}

    def test_rename_keeps_external_id(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        (share_root / "Inbox").mkdir()
        (share_root / "Inbox" / "a.pdf").write_bytes(b"content")
        initial, cursor, _ = drain(adapter, None)
        (share_root / "Archive").mkdir()
        (share_root / "Inbox" / "a.pdf").rename(share_root / "Archive" / "Rechnung.pdf")
        events, _, _ = drain(adapter, cursor)
        [event] = events
        assert event.type is ChangeType.MOVED
        assert event.old_path == "/Inbox/a.pdf"
        assert event.item.external_id == initial[0].item.external_id

    def test_items_carry_hashes(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        (share_root / "a.pdf").write_bytes(b"abc")
        [event], _, _ = drain(adapter, None)
        assert event.item.sha256 == hashlib.sha256(b"abc").hexdigest()
        assert event.item.size == 3
        assert event.item.modified is not None
        assert ":" in event.item.external_id


class TestPreview:
    def test_list_paths_pages_through_the_listing(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        for i in range(7):
            (share_root / "Bills" / f"{i}.pdf").parent.mkdir(exist_ok=True)
            (share_root / "Bills" / f"{i}.pdf").write_bytes(b"x")
        with mock.patch.object(adapter_module, "PAGE_SIZE", 3):
            paths = list(adapter.list_paths())
            assert len(list(adapter.list_paths(limit=4))) == 4
        assert sorted(paths) == [f"/Bills/{i}.pdf" for i in range(7)]

    def test_disabled_share_has_no_preview(
        self,
        enabled,
        online: SimAgent,
    ) -> None:
        services.disable_share(services.share_for_drive(enabled))
        enabled.refresh_from_db()
        with pytest.raises(PreviewNotSupported):
            list(enabled.get_adapter().list_paths())

    def test_unsaved_drive_finds_its_share(self, pairing, sim_share) -> None:
        from sources.models import SourceDrive

        services.update_shares(pairing.device, [sim_share.describe()])
        unsaved = SourceDrive(
            account=pairing.device.account,
            external_id=sim_share.share_id,
            root_path="/",
        )
        adapter = WindowsAgentAdapter(unsaved)
        assert adapter.share is not None
        assert adapter.share.share_id == sim_share.share_id
        assert adapter.native_to_source_path("d:\\documents\\A\\b.pdf") == "/A/b.pdf"
        # pending shares are not served by the agent: no preview yet
        with pytest.raises(PreviewNotSupported):
            list(adapter.list_paths())

    def test_unsaved_drive_of_other_account(self, pairing, sim_share) -> None:
        from sources.models import SourceDrive
        from sources.testing.factories import SourceAccountFactory

        services.update_shares(pairing.device, [sim_share.describe()])
        unsaved = SourceDrive(
            account=SourceAccountFactory(),
            external_id=sim_share.share_id,
            root_path="/",
        )
        assert WindowsAgentAdapter(unsaved).share is None


class TestOffline:
    def test_offline_device_raises_source_offline(self, enabled, pairing) -> None:
        adapter = enabled.get_adapter()
        item = SourceItem(external_id="x", path="/a.pdf")
        started = time.monotonic()
        for call in (
            lambda: adapter.changes(None),
            lambda: adapter.changes("j:x.1"),
            lambda: adapter.exists(item),
            lambda: adapter.open_stream(item),
        ):
            with pytest.raises(SourceOffline):
                call()
        assert time.monotonic() - started < 1

    def test_sync_of_offline_device_is_skipped(
        self,
        enabled,
        pairing,
        agent_settings,
    ) -> None:
        from sources.models import SyncState
        from sources.serialisers import drive_health
        from sources.sync import SyncRunner

        result = SyncRunner(enabled).run(raise_errors=True)
        assert result.status == "offline"
        state = SyncState.objects.get(drive=enabled)
        assert state.last_error == ""
        assert drive_health(type(enabled).objects.get(pk=enabled.pk)) == "offline"

    def test_going_offline_mid_download(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        (share_root / "a.pdf").write_bytes(os.urandom(800_000))
        [event], _, _ = drain(adapter, None)
        online.chunk_size = 100_000
        online.drop_after_chunks = 2
        with (
            adapter.open_stream(event.item) as stream,
            pytest.raises(SourceUnavailable),
        ):
            stream.read()

    def test_revoked_device(self, adapter: WindowsAgentAdapter, pairing) -> None:
        services.revoke(pairing.device)
        adapter._share = None
        with pytest.raises(SourceUnavailable, match="removed"):
            adapter.changes(None)

    def test_drive_without_share(self, enabled) -> None:
        enabled.agent_share.delete()
        adapter = type(enabled).objects.get(pk=enabled.pk).get_adapter()
        with pytest.raises(SourceUnavailable, match="no shared folder"):
            adapter.changes(None)
        assert not adapter.can_upload()


class TestDownload:
    def test_changed_file_is_retried_once(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        content = os.urandom(300_000)
        (share_root / "a.pdf").write_bytes(content)
        [event], _, _ = drain(adapter, None)
        online.chunk_size = 100_000
        online.change_during_download = True  # first attempt only
        with adapter.fetch(event.item) as path:
            assert path.read_bytes() == content
        downloads = [m for m in online.received if m["type"] == "download"]
        assert len(downloads) == 2

    def test_changed_twice_raises(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        from sources_windows_agent.bridge import StreamChanged

        (share_root / "a.pdf").write_bytes(os.urandom(300_000))
        [event], _, _ = drain(adapter, None)
        online.chunk_size = 100_000
        real = online._download

        async def always_changing(message):
            online.change_during_download = True
            await real(message)

        online._download = always_changing
        with pytest.raises(StreamChanged), adapter.fetch(event.item):
            pass  # pragma: no cover

    def test_path_fallback_ids(
        self,
        adapter: WindowsAgentAdapter,
        sim_share,
        share_root: Path,
    ) -> None:
        sim_share.stable_ids = False
        (share_root / "a.pdf").write_bytes(b"x")
        sim_share.index.clear()
        [event], _, _ = drain(adapter, None)
        assert event.item.external_id == "path:/a.pdf"
        with adapter.open_stream(event.item) as stream:
            assert stream.read() == b"x"
        assert adapter.exists(event.item)

    def test_not_found(self, adapter: WindowsAgentAdapter) -> None:
        with pytest.raises(ItemNotFound):
            adapter.open_stream(SourceItem(external_id="path:/x.pdf", path="/x.pdf"))


class TestUpload:
    def test_upload_into_share(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
        tmp_path: Path,
    ) -> None:
        file = tmp_path / "scan.pdf"
        file.write_bytes(os.urandom(1_500_000))
        item = adapter.upload("/Scans/2024", "Scan 2024-12-20.pdf", file)
        assert item.path == "/Scans/2024/Scan 2024-12-20.pdf"
        target = share_root / "Scans" / "2024" / "Scan 2024-12-20.pdf"
        assert target.read_bytes() == file.read_bytes()
        assert item.sha256 == hashlib.sha256(file.read_bytes()).hexdigest()
        assert not item.external_id.startswith("path:")

    def test_conflict_never_overwrites(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
        tmp_path: Path,
    ) -> None:
        (share_root / "scan.pdf").write_bytes(b"original")
        file = tmp_path / "scan.pdf"
        file.write_bytes(b"new")
        with pytest.raises(NameTaken):
            adapter.upload("/", "scan.pdf", file)
        assert [p.name for p in share_root.iterdir()] == ["scan.pdf"]
        assert (share_root / "scan.pdf").read_bytes() == b"original"

    def test_name_taken_while_uploading(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The user saves a file with the name after the upload has started."""
        file = tmp_path / "scan.pdf"
        file.write_bytes(b"new")
        finish = SimAgent._finish_upload

        async def finish_late(agent: SimAgent, message: dict[str, Any]) -> None:
            (share_root / "In" / "scan.pdf").write_bytes(b"original")
            await finish(agent, message)

        monkeypatch.setattr(SimAgent, "_finish_upload", finish_late)
        with pytest.raises(NameTaken):
            adapter.upload("/In", "scan.pdf", file)
        assert [p.name for p in (share_root / "In").iterdir()] == ["scan.pdf"]
        assert (share_root / "In" / "scan.pdf").read_bytes() == b"original"

    def test_uploaded_file_shows_up_as_created(
        self,
        adapter: WindowsAgentAdapter,
        tmp_path: Path,
    ) -> None:
        _, cursor, _ = drain(adapter, None)
        file = tmp_path / "scan.pdf"
        file.write_bytes(b"scan")
        item = adapter.upload("/", "scan.pdf", file)
        events, _, _ = drain(adapter, cursor)
        [event] = events
        assert event.type is ChangeType.CREATED
        assert event.item.external_id == item.external_id

    def test_not_allowed(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        pairing,
        sim_share,
        tmp_path: Path,
    ) -> None:
        sim_share.mode = "read_only"
        harness.run(online.shares_changed())
        harness.run(_until(lambda: not pairing.device.shares.get().uploads_allowed))
        assert not adapter.can_upload()
        file = tmp_path / "a.pdf"
        file.write_bytes(b"x")
        with pytest.raises(UploadNotSupported):
            adapter.upload("/", "a.pdf", file)

    def test_disabled_share_cannot_upload(
        self,
        adapter: WindowsAgentAdapter,
        pairing,
    ) -> None:
        services.disable_share(pairing.device.shares.get())
        assert not adapter.can_upload()

    @pytest.mark.parametrize("name", ["", "a/b.pdf", "..", "a\\b.pdf"])
    def test_invalid_names(
        self,
        adapter: WindowsAgentAdapter,
        tmp_path: Path,
        name: str,
    ) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(b"x")
        with pytest.raises(ValueError, match="Invalid file name"):
            adapter.upload("/", name, file)

    def test_folder_outside_share(
        self,
        adapter: WindowsAgentAdapter,
        tmp_path: Path,
    ) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(b"x")
        with pytest.raises(ValueError, match="leaves"):
            adapter.upload("/../outside", "a.pdf", file)

    def test_offline_upload_is_retryable(
        self,
        enabled,
        pairing,
        tmp_path: Path,
    ) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(b"x")
        adapter = enabled.get_adapter()
        assert adapter.can_upload()
        with pytest.raises(AgentOffline):
            adapter.upload("/", "a.pdf", file)

    def test_interrupted_upload_leaves_nothing(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
        tmp_path: Path,
    ) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(os.urandom(3 * 1024 * 1024))
        online.ignore.add("stream_end")
        with (
            mock.patch("sources_windows_agent.conf.request_timeout", return_value=0.5),
            pytest.raises(SourceUnavailable),
        ):
            adapter.upload("/In", "a.pdf", file)
        harness.run(_until(lambda: not list(share_root.rglob("*"))))


@pytest.fixture
def movable(adapter: WindowsAgentAdapter, online: SimAgent, sim_share: SimShare):
    report_mode(online, sim_share, adapter.drive, "move_rename")
    return adapter


@pytest.fixture
def second(
    pairing,
    enabled,
    sim_share: SimShare,
    tmp_path: Path,
) -> SimShare:
    """Another enabled folder of the same PC."""
    root = tmp_path / "second"
    root.mkdir()
    share = SimShare(share_id="s-2", root=root, name="Second", mode="upload_only")
    services.update_shares(pairing.device, [sim_share.describe(), share.describe()])
    services.enable_share(pairing.device.shares.get(share_id="s-2"), rules=[])
    return share


class TestMove:
    @pytest.mark.parametrize(
        ("code", "error"),
        [
            (protocol.NAME_TAKEN, NameTaken),
            (protocol.CHANGED, FileChanged),
            (protocol.LOCKED, FileLocked),
            (protocol.NOT_FOUND, ItemNotFound),
            (protocol.MODE_NOT_ALLOWED, OperationRefused),
            (protocol.ACCESS_DENIED, OperationRefused),
            (protocol.OUTSIDE_SHARE, OperationRefused),
            (protocol.REFUSED, OperationRefused),
            (protocol.OTHER_VOLUME, NotAtomic),
            (protocol.BUSY, Throttled),
        ],
    )
    @pytest.mark.parametrize("change", ["move", "delete"])
    def test_errors(
        self,
        movable: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
        change: str,
        code: str,
        error: type[Exception],
    ) -> None:
        (share_root / "a.pdf").write_bytes(b"a")
        item = movable.stat_path("/a.pdf")
        online.fail_next_change = code
        with pytest.raises(error):
            if change == "move":
                movable.move(item, "/", "b.pdf")
            else:
                movable.delete(item)
        assert [p.name for p in share_root.iterdir()] == ["a.pdf"]

    def test_the_server_refuses_what_the_pc_does_not_allow(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        """Even if the drive in memory says otherwise."""
        (share_root / "a.pdf").write_bytes(b"a")
        item = adapter.stat_path("/a.pdf")
        adapter.drive.mode = "move_rename"
        with pytest.raises(OperationRefused):
            adapter.move(item, "/", "b.pdf")
        with pytest.raises(OperationRefused):
            adapter.delete(item)
        sent = {m["type"] for m in online.received}
        assert not sent & protocol.MOVE_REQUESTS

    def test_the_agent_refuses_what_its_user_does_not_allow(
        self,
        movable: WindowsAgentAdapter,
        sim_share: SimShare,
        share_root: Path,
    ) -> None:
        """The mode was lowered on the PC, the server does not know it yet."""
        (share_root / "a.pdf").write_bytes(b"a")
        item = movable.stat_path("/a.pdf")
        sim_share.mode = "upload_only"
        with pytest.raises(OperationRefused):
            movable.move(item, "/", "b.pdf")
        with pytest.raises(OperationRefused):
            movable.delete(item)
        assert (share_root / "a.pdf").exists()

    def test_paused(
        self,
        movable: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        (share_root / "a.pdf").write_bytes(b"a")
        item = movable.stat_path("/a.pdf")
        online.paused = True
        harness.run(online.settle())
        with pytest.raises(Throttled):
            movable.move(item, "/", "b.pdf")
        with pytest.raises(Throttled):
            movable.delete(item)

    def test_offline(
        self,
        movable: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        (share_root / "a.pdf").write_bytes(b"a")
        item = movable.stat_path("/a.pdf")
        harness.run(online.stop())
        with pytest.raises(AgentOffline):
            movable.move(item, "/", "b.pdf")

    def test_unknown_state_is_not_moved(self, movable: WindowsAgentAdapter) -> None:
        with pytest.raises(FileChanged):
            movable.move(SourceItem(external_id="1", path="/a.pdf"), "/", "b.pdf")

    def test_file_system_without_ids(
        self,
        movable: WindowsAgentAdapter,
        sim_share: SimShare,
        share_root: Path,
    ) -> None:
        sim_share.stable_ids = False
        (share_root / "a.pdf").write_bytes(b"a")
        moved = movable.move(movable.stat_path("/a.pdf"), "/B", "b.pdf")
        assert moved.external_id == "path:/B/b.pdf"

    def test_deleted_file_goes_to_the_recycle_bin(
        self,
        movable: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        (share_root / "a.pdf").write_bytes(b"a")
        item = movable.stat_path("/a.pdf")
        with pytest.raises(OperationRefused):
            movable.delete(item, reason=Removal.DOCUMENT)  # the mode
        assert online.recycled == []
        removed = movable.delete(item, reason=Removal.IDENTICAL)
        assert removed.place == RemovedTo.RECYCLE_BIN
        assert online.recycled == [share_root / "a.pdf"]

    def test_agent_without_the_feature(
        self,
        connect,
        enabled,
        sim_share: SimShare,
        share_root: Path,
    ) -> None:
        """Before #194 an agent only removes a file to complete a move."""
        agent = connect([sim_share], can_delete=False)
        report_mode(agent, sim_share, enabled, "move_rename_delete")
        assert enabled.mode == "move_rename"
        adapter = enabled.get_adapter()
        assert not adapter.capabilities.delete
        (share_root / "a.pdf").write_bytes(b"a")
        item = adapter.stat_path("/a.pdf")
        with pytest.raises(OperationRefused):
            adapter.delete(item, reason=Removal.DOCUMENT)
        assert adapter.find_removed(item) == RemovedFile()
        removed = adapter.delete(item, reason=Removal.IDENTICAL)
        assert agent.recycled == [share_root / "a.pdf"]
        with pytest.raises(RestoreByHand):
            adapter.restore(removed, "/", "a.pdf")
        sent = [m["body"] for m in agent.received if m["type"] == protocol.DELETE]
        assert [body["reason"] for body in sent] == [protocol.REASON_MOVED]

    def test_list_folder_is_paged(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
    ) -> None:
        for i in range(5):
            (share_root / f"{i}.pdf").write_bytes(b"x")
        with mock.patch.object(adapter_module, "PAGE_SIZE", 2):
            listed = adapter.list_folder("/")
        assert [item.path for item in listed] == [f"/{i}.pdf" for i in range(5)]


class TestMoveDirectly:
    @pytest.fixture
    def pair(
        self,
        second: SimShare,
        sim_share: SimShare,
        connect,
        enabled,
        pairing,
    ) -> tuple[WindowsAgentAdapter, WindowsAgentAdapter, SimAgent]:
        agent = connect([sim_share, second])
        report_mode(agent, sim_share, enabled, "move_rename")
        target = pairing.device.shares.get(share_id="s-2").drive
        return enabled.get_adapter(), target.get_adapter(), agent

    def test_within_the_pc(self, pair, sim_share: SimShare, second: SimShare) -> None:
        source, target, _ = pair
        (sim_share.root / "a.pdf").write_bytes(b"content")
        item = source.stat_path("/a.pdf")
        moved = source.move_directly(item, target, "/New", "b.pdf")
        assert moved.path == "/New/b.pdf"
        assert (second.root / "New" / "b.pdf").read_bytes() == b"content"
        assert not (sim_share.root / "a.pdf").exists()
        assert target.stat(moved).external_id == moved.external_id

    def test_never_replaces(self, pair, sim_share: SimShare, second: SimShare) -> None:
        source, target, _ = pair
        (sim_share.root / "a.pdf").write_bytes(b"a")
        (second.root / "a.pdf").write_bytes(b"b")
        with pytest.raises(NameTaken):
            source.move_directly(source.stat_path("/a.pdf"), target, "/", "a.pdf")
        assert (sim_share.root / "a.pdf").read_bytes() == b"a"
        assert (second.root / "a.pdf").read_bytes() == b"b"

    def test_other_volume_has_to_be_copied(
        self,
        pair,
        sim_share: SimShare,
        second: SimShare,
    ) -> None:
        source, target, _ = pair
        second.volume = "E"
        (sim_share.root / "a.pdf").write_bytes(b"a")
        item = source.stat_path("/a.pdf")
        assert source.move_directly(item, target, "/New", "a.pdf") is None
        assert (sim_share.root / "a.pdf").exists()
        assert not list(second.root.iterdir())

    def test_target_has_to_accept_files(
        self,
        pair,
        sim_share: SimShare,
        second: SimShare,
    ) -> None:
        source, target, agent = pair
        (sim_share.root / "a.pdf").write_bytes(b"a")
        item = source.stat_path("/a.pdf")
        report_mode(agent, second, target.drive, "read_only")
        with pytest.raises(OperationRefused):
            source.move_directly(item, target, "/", "a.pdf")
        # the consumer refuses it as well
        with (
            mock.patch.object(WindowsAgentAdapter, "can_upload", return_value=True),
            pytest.raises(OperationRefused),
        ):
            source.move_directly(item, target, "/", "a.pdf")
        assert not any(m["type"] == protocol.MOVE for m in agent.received)
        assert (sim_share.root / "a.pdf").exists()

    def test_other_sources_and_pcs(self, pair, sim_share: SimShare) -> None:
        source, target, _ = pair
        (sim_share.root / "a.pdf").write_bytes(b"a")
        item = source.stat_path("/a.pdf")
        assert source.move_directly(item, mock.Mock(), "/", "a.pdf") is None
        target.share.device_id += 1
        assert source.move_directly(item, target, "/", "a.pdf") is None


class TestDeleting:
    """What the contract does not cover (#194)."""

    @pytest.fixture
    def trash(self, tmp_path: Path) -> Path:
        return tmp_path / "trash"

    @pytest.fixture
    def deleting(self, online: SimAgent, sim_share: SimShare, enabled, trash: Path):
        """``deleting(...)``: an adapter that may delete, after a change on the PC."""

        def _set(
            *,
            recycle_bin: bool = False,
            trash_folder: bool = True,
            volume: str = "D",
            mode: str = "move_rename_delete",
        ) -> WindowsAgentAdapter:
            sim_share.recycle_bin = recycle_bin
            online.trash_folder = trash if trash_folder else None
            online.trash_volume = volume
            report_mode(online, sim_share, enabled, mode)
            return type(enabled).objects.get(pk=enabled.pk).get_adapter()

        return _set

    @pytest.mark.parametrize(
        ("recycle_bin", "trash_folder", "expected"),
        [
            (True, True, RemovedTo.RECYCLE_BIN),
            (True, False, RemovedTo.RECYCLE_BIN),
            (False, True, RemovedTo.TRASH_FOLDER),
            (False, False, RemovedTo.GONE),
        ],
    )
    def test_where_files_go(
        self,
        deleting,
        share_root: Path,
        *,
        recycle_bin: bool,
        trash_folder: bool,
        expected: RemovedTo,
    ) -> None:
        adapter = deleting(recycle_bin=recycle_bin, trash_folder=trash_folder)
        assert adapter.removes_to == expected
        for name, reason in (("a", Removal.DOCUMENT), ("b", Removal.IDENTICAL)):
            (share_root / name).write_bytes(b"x")
            item = adapter.stat_path(f"/{name}")
            assert adapter.delete(item, reason=reason).place == expected
        assert not list(share_root.iterdir())

    def test_completing_a_move_uses_no_trash_folder(
        self,
        deleting,
        share_root: Path,
        trash: Path,
    ) -> None:
        adapter = deleting()
        (share_root / "a.pdf").write_bytes(b"a")
        removed = adapter.delete(adapter.stat_path("/a.pdf"))
        assert removed.place == RemovedTo.GONE
        assert not trash.exists()

    def test_trash_folder_on_another_volume(
        self,
        deleting,
        share_root: Path,
        trash: Path,
    ) -> None:
        """A copy: the file has another ID in the trash, and again afterwards."""
        adapter = deleting(volume="E")
        (share_root / "a.pdf").write_bytes(b"content")
        item = adapter.stat_path("/a.pdf")
        removed = adapter.delete(item, reason=Removal.DOCUMENT)
        assert removed.path == "/.paperless-trash Documents (s-docs)/a.pdf"
        assert removed.external_id != item.external_id
        assert adapter.find_removed(item) == removed
        restored = adapter.restore(removed, "/", "a.pdf")
        assert (share_root / "a.pdf").read_bytes() == b"content"
        assert restored.etag == item.etag
        assert not [p for p in trash.rglob("*") if p.is_file()]

    def test_purge(self, deleting, share_root: Path, trash: Path) -> None:
        adapter = deleting()
        for name in ("a.pdf", "b.pdf"):
            (share_root / name).write_bytes(name.encode())
        first, second = (
            adapter.delete(adapter.stat_path(f"/{name}"), reason=Removal.DOCUMENT)
            for name in ("a.pdf", "b.pdf")
        )
        adapter.purge(first)
        adapter.purge(first)  # gone already
        (kept,) = [p for p in trash.rglob("*") if p.is_file()]
        assert kept.name == "b.pdf"
        kept.write_bytes(b"changed by the user")
        adapter.purge(second)
        assert kept.exists()
        with pytest.raises(ItemNotFound):
            adapter.restore(second, "/", "b.pdf")

    def test_purge_leaves_the_recycle_bin_alone(
        self,
        deleting,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        adapter = deleting(recycle_bin=True)
        (share_root / "a.pdf").write_bytes(b"a")
        removed = adapter.delete(adapter.stat_path("/a.pdf"), reason=Removal.DOCUMENT)
        adapter.purge(removed)
        assert online.recycle_bin
        assert protocol.PURGE not in {m["type"] for m in online.received}

    def test_purge_needs_the_mode(
        self,
        deleting,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        adapter = deleting()
        (share_root / "a.pdf").write_bytes(b"a")
        removed = adapter.delete(adapter.stat_path("/a.pdf"), reason=Removal.DOCUMENT)
        adapter = deleting(mode="move_rename")
        with pytest.raises(OperationRefused):
            adapter.purge(removed)
        # the consumer checks it as well
        adapter.drive.mode = "move_rename_delete"
        with pytest.raises(OperationRefused):
            adapter.purge(removed)
        assert protocol.PURGE not in {m["type"] for m in online.received}
        assert adapter.restore(removed, "/", "a.pdf").path == "/a.pdf"

    def test_restore_from_the_recycle_bin_without_stable_ids(
        self,
        deleting,
        sim_share: SimShare,
        share_root: Path,
    ) -> None:
        sim_share.stable_ids = False
        adapter = deleting(recycle_bin=True)
        (share_root / "a.pdf").write_bytes(b"a")
        removed = adapter.delete(adapter.stat_path("/a.pdf"), reason=Removal.DOCUMENT)
        with pytest.raises(RestoreByHand):
            adapter.restore(removed, "/", "a.pdf")

    def test_restore_whose_answer_was_lost(self, deleting, share_root: Path) -> None:
        """Asked again while the first attempt was still running."""
        adapter = deleting()
        (share_root / "a.pdf").write_bytes(b"a")
        removed = adapter.delete(adapter.stat_path("/a.pdf"), reason=Removal.DOCUMENT)
        restored = adapter.restore(removed, "/New", "a.pdf")
        assert adapter.restore(removed, "/New", "a.pdf") == restored
        with pytest.raises(ItemNotFound):
            adapter.restore(removed, "/New", "b.pdf")

    def test_refused_and_paused(
        self,
        deleting,
        online: SimAgent,
        share_root: Path,
    ) -> None:
        adapter = deleting(recycle_bin=True)
        (share_root / "a.pdf").write_bytes(b"a")
        item = adapter.stat_path("/a.pdf")
        online.fail_next_change = protocol.REFUSED  # too large for the recycle bin
        with pytest.raises(OperationRefused):
            adapter.delete(item, reason=Removal.DOCUMENT)
        online.paused = True
        harness.run(online.heartbeat())
        harness.run(online.settle())
        with pytest.raises(Throttled):
            adapter.delete(item, reason=Removal.DOCUMENT)
        with pytest.raises(Throttled):
            adapter.find_removed(item)
        assert (share_root / "a.pdf").exists()


class TestDiscardUpload:
    def _upload(self, adapter: WindowsAgentAdapter, tmp_path: Path) -> SourceItem:
        file = tmp_path / "scan.pdf"
        file.write_bytes(b"scan")
        return adapter.upload("/", "scan.pdf", file)

    def test_removes_the_upload(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
        tmp_path: Path,
    ) -> None:
        adapter.discard_upload(self._upload(adapter, tmp_path))
        assert online.deleted == [share_root / "scan.pdf"]
        assert not list(share_root.iterdir())

    def test_keeps_files_of_the_user(
        self,
        adapter: WindowsAgentAdapter,
        share_root: Path,
        tmp_path: Path,
    ) -> None:
        (share_root / "own.pdf").write_bytes(b"own")
        with pytest.raises(OperationRefused):
            adapter.discard_upload(adapter.stat_path("/own.pdf"))
        item = self._upload(adapter, tmp_path)
        (share_root / "scan.pdf").write_bytes(b"changed since")
        with pytest.raises(FileChanged):
            adapter.discard_upload(item)
        assert len(list(share_root.iterdir())) == 2


@pytest.mark.usefixtures("old_agent")
class TestOldAgent:
    def test_uploads_only(
        self,
        adapter: WindowsAgentAdapter,
        online: SimAgent,
        share_root: Path,
        tmp_path: Path,
    ) -> None:
        assert adapter.can_upload()
        assert not adapter.capabilities.move
        assert WindowsAgentAdapter.capabilities.move
        (share_root / "scan.pdf").write_bytes(b"original")
        file = tmp_path / "scan.pdf"
        file.write_bytes(b"new")
        item = adapter.upload("/", "scan.pdf", file)
        assert item.path == "/scan (1).pdf"
        with pytest.raises(OperationRefused):
            adapter.move(item, "/", "b.pdf")
        with pytest.raises(OperationRefused):
            adapter.delete(item)
        with pytest.raises(OperationRefused):
            adapter.discard_upload(item)
        assert not {m["type"] for m in online.received} & {
            protocol.LIST_FOLDER,
            *protocol.MOVE_REQUESTS,
        }

    @pytest.mark.parametrize(
        ("uploads_allowed", "server_mode", "expected"),
        [
            (True, "upload_only", "upload_only"),
            (False, "read_only", "read_only"),
            # uploads were switched off on the server (#190)
            (True, "read_only", "read_only"),
        ],
    )
    def test_update_takes_over_the_mode(
        self,
        connect,
        sim_share: SimShare,
        enabled,
        *,
        uploads_allowed: bool,
        server_mode: str,
        expected: str,
    ) -> None:
        sim_share.uploads_allowed = uploads_allowed
        services.update_shares(
            enabled.agent_share.device,
            [sim_share.describe()],
        )
        type(enabled).objects.filter(pk=enabled.pk).update(mode=server_mode)
        sim_share.mode = ""  # the agent was updated
        agent = connect([sim_share])
        harness.run(agent.settle())
        assert sim_share.mode == expected
        enabled.refresh_from_db()
        assert enabled.mode == expected
        assert enabled.agent_share.mode == expected
        assert enabled.get_adapter().capabilities.move


class TestMapping:
    def test_to_item_normalizes(self) -> None:
        item = to_item(
            {
                "file_id": None,
                "path": "\\Rechnungen\\Übersicht.pdf",
                "size": 5,
                "modified": "2024-03-01T10:22:31.120Z",
                "sha256": "ABC",
                "quick_xor_hash": "q==",
            },
        )
        assert item.path == "/Rechnungen/Übersicht.pdf"
        assert item.external_id == "path:/Rechnungen/Übersicht.pdf"
        assert item.sha256 == "abc"
        assert item.source_hash == "q=="
        assert item.modified.year == 2024
        assert item.etag == "5-2024-03-01T10:22:31.120Z"

    def test_pending_hash(self) -> None:
        item = to_item({"file_id": "1:2", "path": "/a", "size": 1, "modified": None})
        assert item.sha256 is None
        assert item.etag is None
        assert item.modified is None

    def test_to_event(self) -> None:
        event = to_event(
            {"kind": "moved", "item": {"file_id": "1", "path": "/b"}, "old_path": "/a"},
        )
        assert event.type is ChangeType.MOVED
        assert event.old_path == "/a"
        deleted = to_event({"kind": "deleted", "item": {"file_id": "1", "path": "/b"}})
        assert deleted.type is ChangeType.DELETED
        with pytest.raises(Exception, match="Unknown change kind"):
            to_event({"kind": "renamed", "item": {"path": "/b"}})


async def _until(predicate, timeout: float = 5) -> None:
    import asyncio

    from channels.db import database_sync_to_async

    deadline = asyncio.get_running_loop().time() + timeout
    while not await database_sync_to_async(predicate)():
        if asyncio.get_running_loop().time() > deadline:
            msg = "condition not met"
            raise AssertionError(msg)
        await asyncio.sleep(0.02)
