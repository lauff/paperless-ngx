"""Uploads create new files only, never overwrite (#31)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest

from sources.exceptions import NameTaken
from sources.exceptions import SourceUnavailable
from sources.exceptions import UploadNotSupported
from sources.testing.contract import drain
from sources_onedrive import uploads
from sources_onedrive.adapter import OneDriveAdapter
from sources_onedrive.tests.conftest import memory_account
from sources_onedrive.tests.fakes import MemoryDrive

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock


def make_adapter(fake: FakeAccount, root_path: str = "/") -> OneDriveAdapter:
    return OneDriveAdapter(
        MemoryDrive(
            account=memory_account(fake, write=True),
            external_id=fake.drive.id,
            root_path=root_path,
            web_url=fake.drive.web_url,
            mode="upload_only",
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


@pytest.fixture
def small(tmp_path: Path) -> Path:
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"%PDF new scan")
    return path


@pytest.fixture
def large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(uploads, "SIMPLE_UPLOAD_LIMIT", 1000)
    monkeypatch.setattr(uploads, "CHUNK_SIZE", uploads.CHUNK_UNIT)
    path = tmp_path / "big.pdf"
    path.write_bytes(bytes(range(256)) * 4000)  # 1 MB -> 4 chunks of 320 KiB
    return path


def requests_to(graph: GraphMock, host_prefix: str) -> list[httpx.Request]:
    return [r for r in graph.requests if r.url.host.startswith(host_prefix)]


class TestSimpleUpload:
    def test_new_file(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        small: Path,
        graph_httpx: GraphMock,
    ) -> None:
        item = adapter.upload("/Inbox/2024", "scan.pdf", small)
        assert item.path == "/Inbox/2024/scan.pdf"
        assert drive.files()["/Inbox/2024/scan.pdf"] == b"%PDF new scan"
        assert item.external_id == drive.find("/Inbox/2024/scan.pdf").id
        assert item.source_hash
        put = next(r for r in graph_httpx.requests if r.method == "PUT")
        assert put.url.params["@microsoft.graph.conflictBehavior"] == "fail"

    def test_existing_name_is_never_overwritten(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        small: Path,
    ) -> None:
        drive.create("/Inbox/scan.pdf", b"existing original")
        original_id = drive.find("/Inbox/scan.pdf").id
        version = drive.find("/Inbox/scan.pdf").version
        with pytest.raises(NameTaken):
            adapter.upload("/Inbox", "scan.pdf", small)
        existing = drive.find("/Inbox/scan.pdf")
        assert existing.content == b"existing original"
        assert (existing.id, existing.version) == (original_id, version)
        assert list(drive.files()) == ["/Inbox/scan.pdf"]

    def test_root_folder_is_respected(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        small: Path,
    ) -> None:
        adapter = make_adapter(graph_account, root_path="/Documents")
        item = adapter.upload("/", "scan.pdf", small)
        assert item.path == "/scan.pdf"
        assert "/Documents/scan.pdf" in graph_account.drive.files()
        adapter.close()

    def test_upload_shows_up_in_next_delta_as_created(
        self,
        adapter: OneDriveAdapter,
        small: Path,
    ) -> None:
        _, cursor, _ = drain(adapter, None)
        item = adapter.upload("/Inbox", "scan.pdf", small)
        events, _, _ = drain(adapter, cursor)
        assert [(e.type.value, e.item.external_id) for e in events] == [
            ("created", item.external_id),
        ]

    def test_read_only(
        self,
        adapter: OneDriveAdapter,
        small: Path,
        graph_httpx: GraphMock,
    ) -> None:
        adapter.drive.mode = "read_only"
        assert not adapter.can_upload()
        assert not adapter.needs_sign_in()
        with pytest.raises(UploadNotSupported, match="read only"):
            adapter.upload("/Inbox", "scan.pdf", small)
        assert graph_httpx.requests == []

    def test_sign_in_without_write_permission(
        self,
        adapter: OneDriveAdapter,
        graph_account: FakeAccount,
        small: Path,
        graph_httpx: GraphMock,
    ) -> None:
        adapter.drive.account = memory_account(graph_account)
        assert adapter.needs_sign_in()
        assert not adapter.can_upload()
        with pytest.raises(UploadNotSupported, match="Sign in"):
            adapter.upload("/Inbox", "scan.pdf", small)
        assert graph_httpx.requests == []
        adapter.drive.account = memory_account(graph_account, write=True)
        assert adapter.can_upload()

    @pytest.mark.parametrize("name", ["", "a/b.pdf", "a\\b.pdf", "..", "."])
    def test_invalid_names(
        self,
        adapter: OneDriveAdapter,
        small: Path,
        name: str,
    ) -> None:
        with pytest.raises(ValueError, match="Invalid file name"):
            adapter.upload("/Inbox", name, small)

    def test_folder_outside_source_is_rejected(
        self,
        adapter: OneDriveAdapter,
        small: Path,
    ) -> None:
        with pytest.raises(ValueError, match="leaves the source root"):
            adapter.upload("/../outside", "scan.pdf", small)


class TestUploadSession:
    def test_chunks(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        large: Path,
        graph_httpx: GraphMock,
    ) -> None:
        item = adapter.upload("/Inbox", "big.pdf", large)
        assert item.path == "/Inbox/big.pdf"
        assert drive.files()["/Inbox/big.pdf"] == large.read_bytes()
        chunks = [r for r in requests_to(graph_httpx, "upload") if r.method == "PUT"]
        assert len(chunks) == 4
        assert all("Authorization" not in r.headers for r in chunks)
        session = next(
            r
            for r in graph_httpx.requests
            if r.url.path.endswith("createUploadSession")
        )
        assert b'"fail"' in session.content

    def test_name_taken_during_the_upload(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        large: Path,
    ) -> None:
        drive.create("/Inbox/big.pdf", b"existing")
        with pytest.raises(NameTaken):
            adapter.upload("/Inbox", "big.pdf", large)
        assert drive.files() == {"/Inbox/big.pdf": b"existing"}

    def test_failed_chunk_resumes_at_expected_offset(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        large: Path,
        graph_httpx: GraphMock,
    ) -> None:
        state = {"failed": False}

        def flaky(request: httpx.Request, response: httpx.Response):
            if (
                request.url.host.startswith("upload")
                and request.method == "PUT"
                and request.headers["Content-Range"].startswith("bytes 327680-")
                and not state["failed"]
            ):
                state["failed"] = True
                return httpx.Response(503, headers={"Retry-After": "0"})
            return response

        # the hook runs after the mock stored the chunk: the retry must ask the
        # session where to continue instead of resending blindly
        graph_httpx.hooks.append(flaky)
        item = adapter.upload("/Inbox", "big.pdf", large)
        assert drive.files()[item.path] == large.read_bytes()
        assert any(
            r.method == "GET" and r.url.host.startswith("upload")
            for r in graph_httpx.requests
        )

    def test_network_error_on_chunk_is_retried(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        large: Path,
        graph_httpx: GraphMock,
    ) -> None:
        state = {"left": 1}

        def drop(request: httpx.Request, response: httpx.Response):
            if (
                request.url.host.startswith("upload")
                and request.method == "PUT"
                and state["left"]
            ):
                state["left"] -= 1
                raise httpx.WriteError("connection reset")
            return response

        graph_httpx.hooks.append(drop)
        item = adapter.upload("/Inbox", "big.pdf", large)
        assert drive.files()[item.path] == large.read_bytes()

    def test_persistent_failure_cancels_session(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        large: Path,
        graph_httpx: GraphMock,
    ) -> None:
        graph_httpx.inject(
            500,
            times=100,
            match=lambda r: r.url.host.startswith("upload") and r.method == "PUT",
        )
        with pytest.raises(SourceUnavailable, match="Upload failed"):
            adapter.upload("/Inbox", "big.pdf", large)
        assert any(r.method == "DELETE" for r in requests_to(graph_httpx, "upload"))
        assert drive.files() == {}

    def test_expired_session(
        self,
        adapter: OneDriveAdapter,
        large: Path,
        graph_httpx: GraphMock,
    ) -> None:
        graph_httpx.hooks.append(
            lambda request, response: (
                httpx.Response(404)
                if request.url.host.startswith("upload") and request.method == "PUT"
                else response
            ),
        )
        with pytest.raises(SourceUnavailable, match="expired"):
            adapter.upload("/Inbox", "big.pdf", large)

    def test_chunk_size_must_be_multiple_of_320k(
        self,
        adapter: OneDriveAdapter,
        large: Path,
    ) -> None:
        with pytest.raises(ValueError, match="320 KiB"):
            uploads.upload_file(
                adapter.client,
                adapter.drive_id,
                "/x.pdf",
                large,
                chunk_size=1000,
            )


class TestNeverDestructive:
    def test_no_request_ever_uses_replace_or_delete_on_items(
        self,
        adapter: OneDriveAdapter,
        drive: FakeGraphDrive,
        small: Path,
        large: Path,
        graph_httpx: GraphMock,
    ) -> None:
        drive.create("/Inbox/scan.pdf", b"x")
        drive.create("/Inbox/big.pdf", b"y")
        for name, file in (("scan.pdf", small), ("big.pdf", large)):
            with pytest.raises(NameTaken):
                adapter.upload("/Inbox", name, file)
            adapter.upload("/Inbox", f"new-{name}", file)
        drain(adapter, None)
        for request in graph_httpx.requests:
            if request.url.host == "graph.microsoft.com":
                assert request.method in {"GET", "PUT", "POST"}
                assert b"replace" not in request.content
                assert "replace" not in str(request.url)
                assert "rename" not in str(request.url)
