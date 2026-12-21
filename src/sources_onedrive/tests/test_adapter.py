"""OneDrive adapter behavior beyond the contract suite (#27, #28, #29)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from sources.adapters import ChangeType
from sources.adapters import SourceItem
from sources.exceptions import AuthExpired
from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.hashing import quickxor_bytes
from sources.registry import registry
from sources.testing.contract import drain
from sources_onedrive.adapter import OneDriveAdapter
from sources_onedrive.adapter import content_changed
from sources_onedrive.adapter import node_from_entry
from sources_onedrive.adapter import path_from_parent_reference
from sources_onedrive.store import Node
from sources_onedrive.tests.conftest import memory_account
from sources_onedrive.tests.fakes import MemoryDrive

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings

    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock


def make_adapter(
    fake: FakeAccount,
    drive: FakeGraphDrive | None = None,
    root_path: str = "/",
    web_url: str | None = None,
    pk: int | None = None,
) -> OneDriveAdapter:
    drive = drive or fake.drive
    return OneDriveAdapter(
        MemoryDrive(
            account=memory_account(fake),
            external_id=drive.id,
            root_path=root_path,
            web_url=drive.web_url if web_url is None else web_url,
            pk=pk,
        ),
        sleep=lambda s: None,
    )


@pytest.fixture
def drive(graph_account: FakeAccount) -> FakeGraphDrive:
    return graph_account.drive


@pytest.fixture
def adapter(
    graph_httpx: GraphMock,
    graph_account: FakeAccount,
) -> Iterator[OneDriveAdapter]:
    adapter = make_adapter(graph_account)
    yield adapter
    adapter.close()


def is_download(request: httpx.Request) -> bool:
    return request.url.host.startswith("download.")


class BreakingStream(httpx.SyncByteStream):
    """Yields ``content[:fail_at]`` in small chunks, then drops the connection."""

    def __init__(self, content: bytes, fail_at: int) -> None:
        self.content = content
        self.fail_at = fail_at

    def __iter__(self):
        for i in range(0, self.fail_at, 65536):
            yield self.content[i : min(i + 65536, self.fail_at)]
        raise httpx.ReadError("connection reset by peer")


def by_type(events, kind: ChangeType) -> dict[str, SourceItem]:
    return {e.item.path: e.item for e in events if e.type is kind}


class TestRegistration:
    def test_registered(self) -> None:
        assert registry.get("onedrive") is OneDriveAdapter

    def test_capabilities(self) -> None:
        caps = OneDriveAdapter.capabilities
        assert caps.stable_ids
        assert caps.preview
        assert caps.interactive_auth
        assert caps.upload


class TestDelta:
    def test_items_carry_hashes_and_metadata(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/Finance/invoice.pdf", b"%PDF-1.4 invoice")
        events, _, reset = drain(adapter, None)
        assert reset
        item = events[0].item
        assert item.path == "/Finance/invoice.pdf"
        assert item.external_id == drive.find("/Finance/invoice.pdf").id
        assert item.source_hash == quickxor_bytes(b"%PDF-1.4 invoice")
        assert item.size == 16
        assert item.mime_type == "application/pdf"
        assert item.etag
        assert item.ctag
        assert item.modified is not None
        assert item.extra["sha1"]
        assert item.extra["web_url"].endswith("/Finance/invoice.pdf")

    def test_business_drive_has_sha256(
        self,
        graph_httpx: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        library = graph_httpx.sites[0].drives[0]
        library.create("/a.pdf", b"abc")
        adapter = make_adapter(graph_business_account, library)
        events, _, _ = drain(adapter, None)
        assert events[0].item.sha256 == (
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        )
        adapter.close()

    def test_moving_a_folder_moves_all_files_without_download(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/Finance/2024/a.pdf", b"a")
        drive.create("/Finance/2024/Q1/b.pdf", b"b")
        drive.create("/Finance/c.pdf", b"c")
        drive.create("/Other/d.pdf", b"d")
        initial, cursor, _ = drain(adapter, None)
        ids = {e.item.path: e.item.external_id for e in initial}
        graph_httpx.requests.clear()
        drive.move("/Finance/2024", "/Archive/Finance 2024")
        events, _, reset = drain(adapter, cursor)
        assert not reset
        assert {e.type for e in events} == {ChangeType.MOVED}
        moved = {e.old_path: e.item for e in events}
        assert set(moved) == {"/Finance/2024/a.pdf", "/Finance/2024/Q1/b.pdf"}
        assert moved["/Finance/2024/a.pdf"].path == "/Archive/Finance 2024/a.pdf"
        assert moved["/Finance/2024/Q1/b.pdf"].path == "/Archive/Finance 2024/Q1/b.pdf"
        assert moved["/Finance/2024/a.pdf"].external_id == ids["/Finance/2024/a.pdf"]
        assert not any(is_download(r) for r in graph_httpx.requests)

    def test_renaming_a_folder(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/Scans/x.pdf", b"x")
        _, cursor, _ = drain(adapter, None)
        drive.move("/Scans", "/Scans 2024")
        events, _, _ = drain(adapter, cursor)
        assert [(e.type, e.old_path, e.item.path) for e in events] == [
            (ChangeType.MOVED, "/Scans/x.pdf", "/Scans 2024/x.pdf"),
        ]

    def test_move_and_modify_in_one_run(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/a.pdf", b"one")
        _, cursor, _ = drain(adapter, None)
        drive.move("/a.pdf", "/F/b.pdf")
        drive.modify("/F/b.pdf", b"two")
        events, _, _ = drain(adapter, cursor)
        assert [e.type for e in events] == [ChangeType.MOVED, ChangeType.MODIFIED]
        assert events[0].old_path == "/a.pdf"
        assert events[1].item.source_hash == quickxor_bytes(b"two")

    def test_create_and_delete_between_runs_yields_nothing(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        _, cursor, _ = drain(adapter, None)
        drive.create("/tmp.pdf", b"t")
        drive.delete("/tmp.pdf")
        events, _, _ = drain(adapter, cursor)
        assert events == []

    @pytest.mark.parametrize("report_children", [True, False])
    def test_deleting_a_folder_deletes_its_files(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        report_children: bool,  # noqa: FBT001
    ) -> None:
        drive = graph_account.drive
        drive.report_deleted_children = report_children
        drive.create("/Old/a.pdf", b"a")
        drive.create("/Old/Sub/b.pdf", b"b")
        drive.create("/keep.pdf", b"k")
        adapter = make_adapter(graph_account)
        _, cursor, _ = drain(adapter, None)
        drive.delete("/Old")
        events, cursor, _ = drain(adapter, cursor)
        assert set(by_type(events, ChangeType.DELETED)) == {
            "/Old/a.pdf",
            "/Old/Sub/b.pdf",
        }
        assert len(events) == 2
        # the tree no longer knows them: recreating gives CREATED
        drive.create("/Old/a.pdf", b"a2")
        events, _, _ = drain(adapter, cursor)
        assert set(by_type(events, ChangeType.CREATED)) == {"/Old/a.pdf"}
        adapter.close()

    def test_folders_and_root_are_not_reported(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.ensure_folder("/Empty/Deeper")
        drive.create("/F/a.pdf", b"a")
        events, cursor, _ = drain(adapter, None)
        assert [e.item.path for e in events] == ["/F/a.pdf"]
        # a change inside reports the ancestors in delta, but not as events
        drive.create("/F/b.pdf", b"b")
        events, _, _ = drain(adapter, cursor)
        assert [e.item.path for e in events] == ["/F/b.pdf"]

    def test_paging_with_many_files(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        for i in range(25):
            drive.create(f"/F{i % 3}/file {i}.pdf", b"x" * i)
        drive.page_size = 4
        pages = 0
        cursor = None
        paths: set[str] = set()
        while True:
            batch = adapter.changes(cursor)
            pages += 1
            assert batch.reset
            paths |= {e.item.path for e in batch.events}
            cursor = batch.cursor
            if not batch.has_more:
                break
        assert pages > 5
        assert len(paths) == 25
        assert json.loads(cursor)["f"] is False

    def test_continued_full_listing_is_marked_resumed(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        for i in range(10):
            drive.create(f"/file {i}.pdf", b"x")
        drive.page_size = 4
        first = adapter.changes(None)
        assert first.reset
        assert not first.resumed
        second = adapter.changes(first.cursor)
        assert second.reset
        assert second.resumed
        assert not adapter.changes(second.cursor).has_more

    def test_expired_link_during_full_listing_starts_over(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        for i in range(10):
            drive.create(f"/file {i}.pdf", b"x")
        drive.page_size = 4
        first = adapter.changes(None)
        graph_httpx.inject(410, times=1, code="resyncRequired")
        again = adapter.changes(first.cursor)
        assert again.reset
        assert not again.resumed  # the core must forget what it saw before

    def test_410_resync_lists_same_ids(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/a.pdf", b"a")
        drive.create("/F/b.pdf", b"b")
        initial, cursor, _ = drain(adapter, None)
        drive.expire_tokens()
        drive.create("/F/c.pdf", b"c")
        events, _, reset = drain(adapter, cursor)
        assert reset
        assert all(e.type is ChangeType.CREATED for e in events)
        before = {e.item.path: e.item.external_id for e in initial}
        after = {e.item.path: e.item.external_id for e in events}
        assert set(after) == {"/a.pdf", "/F/b.pdf", "/F/c.pdf"}
        for path, item_id in before.items():
            assert after[path] == item_id

    def test_stale_cursor_after_crash_falls_back_to_full_listing(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/a.pdf", b"a")
        _, cursor, _ = drain(adapter, None)
        drive.create("/b.pdf", b"b")
        # the core processed this page but crashed before saving its cursor
        adapter.changes(cursor)
        drive.create("/c.pdf", b"c")
        events, _, reset = drain(adapter, cursor)
        assert reset
        assert {e.item.path for e in events} == {"/a.pdf", "/b.pdf", "/c.pdf"}

    def test_cursor_of_other_drive_is_rejected(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        graph_business_account: FakeAccount,
    ) -> None:
        a = make_adapter(graph_account)
        b = make_adapter(graph_business_account)
        _, cursor_a, _ = drain(a, None)
        _, _, reset = drain(b, cursor_a)
        assert reset
        a.close()
        b.close()

    def test_lost_state_file_falls_back_to_full_listing(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        graph_account.drive.create("/a.pdf", b"a")
        adapter = make_adapter(graph_account)
        _, cursor, _ = drain(adapter, None)
        path = adapter.store.path
        adapter.close()
        path.unlink()
        adapter = make_adapter(graph_account)
        events, _, reset = drain(adapter, cursor)
        assert reset
        assert [e.item.path for e in events] == ["/a.pdf"]
        adapter.close()

    def test_failed_page_leaves_tree_untouched(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
        settings: Settings,
    ) -> None:
        settings.SOURCES_ONEDRIVE_MAX_RETRIES = 1
        drive.create("/a.pdf", b"a")
        _, cursor, _ = drain(adapter, None)
        generation = adapter.store.generation
        drive.create("/b.pdf", b"b")
        graph_httpx.inject(503, match=r"/delta$")
        with pytest.raises(Throttled):
            adapter.changes(cursor)
        assert adapter.store.generation == generation
        events, _, reset = drain(adapter, cursor)
        assert not reset
        assert [e.item.path for e in events] == ["/b.pdf"]

    def test_revoked_account_raises_auth_expired(
        self,
        adapter: OneDriveAdapter,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        graph_httpx.revoke(graph_account)
        with pytest.raises(AuthExpired):
            adapter.changes(None)

    def test_missing_links_is_an_error(
        self,
        adapter: OneDriveAdapter,
        graph_httpx: GraphMock,
        httpx_mock,
    ) -> None:
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(200, json={"value": []})
                if request.url.path.endswith("/delta")
                else response
            ),
        )
        with pytest.raises(SourceUnavailable):
            adapter.changes(None)


class TestRootFolder:
    def test_moves_across_the_root_boundary(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Docs/in.pdf", b"in")
        drive.create("/Outside/out.pdf", b"out")
        adapter = make_adapter(graph_account, root_path="/docs")  # case-insensitive
        initial, cursor, _ = drain(adapter, None)
        assert [e.item.path for e in initial] == ["/in.pdf"]
        drive.move("/Docs/in.pdf", "/Outside/in.pdf")
        drive.move("/Outside/out.pdf", "/Docs/Sub/out.pdf")
        events, _, _ = drain(adapter, cursor)
        assert set(by_type(events, ChangeType.DELETED)) == {"/in.pdf"}
        assert set(by_type(events, ChangeType.CREATED)) == {"/Sub/out.pdf"}
        adapter.close()

    def test_moving_the_root_folder_itself(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Docs/a.pdf", b"a")
        adapter = make_adapter(graph_account, root_path="/Docs")
        _, cursor, _ = drain(adapter, None)
        drive.move("/Docs", "/Renamed")
        events, _, _ = drain(adapter, cursor)
        assert [(e.type, e.item.path) for e in events] == [
            (ChangeType.DELETED, "/a.pdf"),
        ]
        adapter.close()

    def test_exists_is_false_outside_root(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Docs/a.pdf", b"a")
        adapter = make_adapter(graph_account, root_path="/Docs")
        events, _, _ = drain(adapter, None)
        item = events[0].item
        assert adapter.exists(item)
        drive.move("/Docs/a.pdf", "/Elsewhere/a.pdf")
        assert not adapter.exists(item)
        adapter.close()


class TestContent:
    def _item(self, adapter: OneDriveAdapter, path: str) -> SourceItem:
        events, _, _ = drain(adapter, None)
        return next(e.item for e in events if e.item.path == path)

    def test_streams_in_chunks(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        content = bytes(range(256)) * 20000  # ~5 MB
        drive.create("/big.pdf", content)
        item = self._item(adapter, "/big.pdf")
        with adapter.open_stream(item) as stream:
            first = stream.read(1000)
            rest = stream.read()
        assert first + rest == content
        download = [r for r in graph_httpx.requests if is_download(r)]
        assert len(download) == 1
        assert "Authorization" not in download[0].headers

    def test_stale_item_metadata_still_downloads_current_content(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/a.pdf", b"old")
        item = self._item(adapter, "/a.pdf")
        drive.modify("/a.pdf", b"new content")
        with adapter.open_stream(item) as stream:
            assert stream.read() == b"new content"

    def test_folder_is_not_found(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        folder = drive.ensure_folder("/F")
        with pytest.raises(ItemNotFound):
            adapter.open_stream(SourceItem(external_id=folder.id, path="/F"))
        assert not adapter.exists(SourceItem(external_id=folder.id, path="/F"))

    def test_range(self, adapter: OneDriveAdapter, drive: FakeGraphDrive) -> None:
        drive.create("/a.pdf", b"0123456789")
        item = self._item(adapter, "/a.pdf")
        with adapter.open_range(item, 2, 5) as stream:
            assert stream.read() == b"2345"
        with adapter.open_range(item, 7) as stream:
            assert stream.read() == b"789"
        with adapter.open_range(item, 20) as stream:
            assert stream.read() == b""
        with pytest.raises(ValueError, match="Invalid range"):
            adapter.open_range(item, 5, 2)

    def test_resumes_after_connection_loss(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        content = bytes(range(256)) * 12000  # ~3 MB
        drive.create("/a.pdf", content)
        item = self._item(adapter, "/a.pdf")
        state = {"broken": False}

        def break_once(request: httpx.Request, response: httpx.Response):
            if is_download(request) and not state["broken"]:
                state["broken"] = True
                return httpx.Response(
                    200,
                    stream=BreakingStream(response.content, 1_000_000),
                )
            return response

        graph_httpx.hooks.append(break_once)
        with adapter.open_stream(item) as stream:
            assert stream.read() == content
        ranges = [
            r.headers.get("Range") for r in graph_httpx.requests if is_download(r)
        ]
        assert ranges == [None, "bytes=1000000-"]

    def test_resume_when_server_ignores_range(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        content = bytes(range(256)) * 4000
        drive.create("/a.pdf", content)
        item = self._item(adapter, "/a.pdf")
        calls = {"n": 0}

        def hook(request: httpx.Request, response: httpx.Response):
            if not is_download(request):
                return response
            calls["n"] += 1
            full = drive.find("/a.pdf").content
            if calls["n"] == 1:
                return httpx.Response(200, stream=BreakingStream(full, 300_000))
            return httpx.Response(200, content=full)  # ignores Range

        graph_httpx.hooks.append(hook)
        with adapter.open_stream(item) as stream:
            assert stream.read() == content

    def test_gives_up_after_repeated_connection_loss(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/a.pdf", b"A" * 100)
        item = self._item(adapter, "/a.pdf")
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(200, stream=BreakingStream(b"", 0))
                if is_download(request)
                else response
            ),
        )
        with pytest.raises(SourceUnavailable, match="interrupted"):
            with adapter.open_stream(item) as stream:
                stream.read()

    def test_size_mismatch_is_detected(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/a.pdf", b"full content")
        item = self._item(adapter, "/a.pdf")
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(200, content=response.content[:4])
                if is_download(request)
                else response
            ),
        )
        with pytest.raises(SourceUnavailable, match="incomplete"):
            with adapter.open_stream(item) as stream:
                stream.read()

    def test_hash_mismatch_is_detected(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/a.pdf", b"real content")
        item = self._item(adapter, "/a.pdf")
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(200, content=b"fake content")
                if is_download(request)
                else response
            ),
        )
        with pytest.raises(SourceUnavailable, match="quickXorHash"):
            with adapter.open_stream(item) as stream:
                stream.read()

    def test_fetch_removes_temp_file_on_failed_download(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        from sources import conf

        drive.create("/a.pdf", b"real content")
        item = self._item(adapter, "/a.pdf")
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(200, content=b"x") if is_download(request) else response
            ),
        )
        with pytest.raises(SourceUnavailable), adapter.fetch(item):
            pass  # pragma: no cover
        assert list(conf.tmp_dir().rglob("*")) == []

    def test_expired_download_url_is_renewed(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/a.pdf", b"content")
        item = self._item(adapter, "/a.pdf")
        state = {"expired": 1}

        def expiring(request: httpx.Request, response: httpx.Response):
            if is_download(request) and state["expired"]:
                state["expired"] -= 1
                return httpx.Response(401, text="expired")
            return response

        graph_httpx.hooks.append(expiring)
        with adapter.open_stream(item) as stream:
            assert stream.read() == b"content"

    def test_deleted_between_metadata_and_download(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/a.pdf", b"content")
        item = self._item(adapter, "/a.pdf")
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(404) if is_download(request) else response
            ),
        )
        with pytest.raises(ItemNotFound):
            adapter.open_stream(item)

    def test_download_server_error(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/a.pdf", b"content")
        item = self._item(adapter, "/a.pdf")
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(500) if is_download(request) else response
            ),
        )
        with pytest.raises(SourceUnavailable, match="HTTP 500"):
            adapter.open_stream(item)


class TestPreview:
    def test_list_paths_with_root_folder(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Docs/a.pdf", b"a")
        drive.create("/Docs/Sub/b.pdf", b"b")
        drive.create("/Other/c.pdf", b"c")
        adapter = make_adapter(graph_account, root_path="/Docs")
        assert sorted(adapter.list_paths()) == ["/Sub/b.pdf", "/a.pdf"]
        assert not adapter.store.path.exists() or adapter.store.count() == 0
        adapter.close()


class TestKnownPaths:
    """Rule preview of a saved drive from the local tree, without Graph."""

    def test_unsaved_drive_has_none(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/a.pdf", b"a")
        drain(adapter, None)
        assert adapter.known_paths() is None

    def test_none_before_first_sync(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        adapter = make_adapter(graph_account, pk=7)
        assert adapter.known_paths() is None
        assert not adapter._store_file().exists()
        adapter.close()

    def test_partial_during_first_listing_then_complete(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        for i in range(10):
            drive.create(f"/Docs/file {i}.pdf", b"x")
        drive.create("/Other/c.pdf", b"c")
        drive.page_size = 4
        adapter = make_adapter(graph_account, root_path="/Docs", pk=7)
        batch = adapter.changes(None)
        assert batch.has_more
        sent = len(graph_httpx.requests)
        known = adapter.known_paths()
        assert known is not None
        assert known.complete is False
        partial = list(known.paths)
        assert 0 < len(partial) < 10
        assert all(p.startswith("/file ") for p in partial)
        drain(adapter, batch.cursor)
        known = adapter.known_paths()
        assert known.complete is True
        assert len(list(known.paths)) == 10
        assert len(list(adapter.known_paths(limit=3).paths)) == 3
        assert len(graph_httpx.requests) > sent  # only drain asked Graph
        sent = len(graph_httpx.requests)
        list(adapter.known_paths().paths)
        assert len(graph_httpx.requests) == sent
        adapter.close()

    def test_complete_flag_survives_incremental_pages_and_resets_on_clear(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/a.pdf", b"a")
        adapter = make_adapter(graph_account, pk=8)
        _, cursor, _ = drain(adapter, None)
        drive.create("/b.pdf", b"b")
        drain(adapter, cursor)
        assert adapter.store.complete
        adapter.store.begin()
        adapter.store.clear("new-epoch")
        adapter.store.commit()
        assert not adapter.store.complete
        adapter.close()


class TestLinks:
    def test_web_url_from_item_extra(self, adapter: OneDriveAdapter) -> None:
        item = SourceItem("id", "/a.pdf", extra={"web_url": "https://x/y"})
        assert adapter.web_url(item) == "https://x/y"

    def test_web_url_from_tree(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
    ) -> None:
        drive.create("/F/a.pdf", b"a")
        drain(adapter, None)
        item_id = drive.find("/F/a.pdf").id
        assert adapter.web_url(SourceItem(item_id, "/F/a.pdf")).endswith("/F/a.pdf")

    def test_web_url_built_from_library_url(
        self,
        graph_httpx: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        library = graph_httpx.sites[0].drives[0]
        adapter = make_adapter(
            graph_business_account,
            library,
            root_path="/Root Folder",
        )
        url = adapter.web_url(SourceItem("unknown", "/A/b c.pdf"))
        assert url == (
            "https://contoso.sharepoint.com/sites/HR/Shared%20Documents"
            "/Root%20Folder/A/b%20c.pdf"
        )
        adapter.close()

    def test_web_url_none_for_personal_without_metadata(
        self,
        adapter: OneDriveAdapter,
    ) -> None:
        assert adapter.web_url(SourceItem("unknown", "/a.pdf")) is None


class TestNativePaths:
    LIB = "https://contoso.sharepoint.com/sites/HR/Shared%20Documents"

    def _adapter(self, graph_account, root_path: str = "/") -> OneDriveAdapter:
        return make_adapter(graph_account, root_path=root_path, web_url=self.LIB)

    @pytest.mark.parametrize(
        ("native", "expected"),
        [
            (LIB, "/"),
            (LIB + "/", "/"),
            (LIB + "/Policies/2024/x.pdf", "/Policies/2024/x.pdf"),
            (LIB + "/Scans/**", "/Scans/**"),
            (
                "https://contoso.sharepoint.com/sites/hr/shared%20documents/A",
                "/A",
            ),
            (
                (
                    "https://contoso.sharepoint.com/sites/HR/Shared%20Documents/Forms/"
                    "AllItems.aspx?id=%2Fsites%2FHR%2FShared%20Documents%2FFotos&viewid=1"
                ),
                "/Fotos",
            ),
        ],
    )
    def test_translates(self, graph_account, native: str, expected: str) -> None:
        assert self._adapter(graph_account).native_to_source_path(native) == expected

    def test_root_folder(self, graph_account) -> None:
        adapter = self._adapter(graph_account, "/Policies")
        assert (
            adapter.native_to_source_path(self.LIB + "/Policies/a/b.pdf") == "/a/b.pdf"
        )
        assert adapter.native_to_source_path(self.LIB + "/Policies") == "/"
        with pytest.raises(ValueError, match="root folder"):
            adapter.native_to_source_path(self.LIB + "/Other/b.pdf")

    def test_other_library_on_same_host(self, graph_account) -> None:
        with pytest.raises(ValueError, match="outside the library"):
            self._adapter(graph_account).native_to_source_path(
                "https://contoso.sharepoint.com/sites/Finance/Shared%20Documents/x",
            )

    @pytest.mark.parametrize(
        "native",
        [
            "/Scans/**",
            "*.jpg",
            "https://other.sharepoint.com/sites/HR/Shared%20Documents/x",
            "C:\\Users\\me\\OneDrive\\x.pdf",
        ],
    )
    def test_not_native(self, graph_account, native: str) -> None:
        assert self._adapter(graph_account).native_to_source_path(native) is None

    def test_personal_onedrive_urls_are_not_path_based(self, graph_account) -> None:
        adapter = make_adapter(
            graph_account,
            web_url="https://onedrive.live.com/?id=root",
        )
        assert (
            adapter.native_to_source_path("https://onedrive.live.com/?id=ABC!12")
            is None
        )


class TestHelpers:
    def test_node_from_entry_skips_remote_items_and_unknown(self) -> None:
        assert (
            node_from_entry({"id": "1", "name": "x", "remoteItem": {}, "file": {}})
            is None
        )
        assert node_from_entry({"id": "1", "name": "x"}) is None

    def test_package_is_a_folder(self) -> None:
        node = node_from_entry(
            {"id": "1", "name": "Notebook", "package": {"type": "oneNote"}},
        )
        assert node is not None
        assert node.is_folder

    @pytest.mark.parametrize(
        ("old", "new", "changed"),
        [
            ({"qxh": "h1", "size": 1}, {"qxh": "h1", "size": 1, "name": "b"}, False),
            ({"qxh": "h1", "size": 1}, {"qxh": "h2", "size": 1}, True),
            ({"sha256": "s", "size": 1}, {"sha256": "s", "size": 2}, True),
            ({"ctag": "c1"}, {"ctag": "c1", "etag": "e2"}, False),
            ({"ctag": "c1"}, {"ctag": "c2"}, True),
            ({"etag": "e1"}, {"etag": "e2"}, True),
        ],
    )
    def test_content_changed(self, old: dict, new: dict, changed: bool) -> None:  # noqa: FBT001
        def node(fields: dict) -> Node:
            return Node(
                **{
                    "id": "1",
                    "parent_id": None,
                    "name": "a",
                    "is_folder": False,
                    **fields,
                },
            )

        assert content_changed(node(old), node(new)) is changed

    @pytest.mark.parametrize(
        ("ref", "expected"),
        [
            ("/drive/root:", "/a.pdf"),
            ("/drive/root:/F%20G", "/F G/a.pdf"),
            ("/drives/X/root:/F", "/F/a.pdf"),
            (None, None),
            ("/drive/items/1", None),
        ],
    )
    def test_path_from_parent_reference(self, ref, expected) -> None:
        entry = {"name": "a.pdf", "parentReference": {"path": ref} if ref else {}}
        assert path_from_parent_reference(entry) == expected
