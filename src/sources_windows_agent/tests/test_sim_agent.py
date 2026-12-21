"""The simulated agent itself, including fault injection (#84)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import TYPE_CHECKING
from typing import Any

import pytest

from sources_windows_agent import protocol
from sources_windows_agent.testing import harness
from sources_windows_agent.testing.sim_agent import SimAgent
from sources_windows_agent.testing.sim_agent import SimShare

if TYPE_CHECKING:
    from pathlib import Path


class QueueTransport:
    """In-memory transport: the test plays the server."""

    def __init__(self) -> None:
        self.close_code: int | None = None
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[str | bytes] = []
        self.new_frame = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.sent.append(text)
        self.new_frame.set()

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)
        self.new_frame.set()

    async def receive(self) -> str | bytes | None:
        frame = await self.inbox.get()
        if frame is None:
            self.close_code = self.close_code or 1000
        return frame

    async def close(self, code: int = 1000) -> None:
        self.close_code = code
        await self.inbox.put(None)

    def messages(self, kind: str | None = None) -> list[dict[str, Any]]:
        result = [json.loads(f) for f in self.sent if isinstance(f, str)]
        return [m for m in result if kind is None or m["type"] == kind]

    def chunks(self) -> list[bytes]:
        return [f for f in self.sent if isinstance(f, bytes)]


class Server:
    """Drives a :class:`SimAgent` over a :class:`QueueTransport`."""

    def __init__(self, shares: list[SimShare], **kwargs: Any) -> None:
        self.transport = QueueTransport()
        self.agent = SimAgent(self.transport, shares, **kwargs)

    async def start(self, states: dict[str, str] | None = None) -> None:
        task = asyncio.ensure_future(self.agent.start())
        hello = await self.wait_for(protocol.HELLO)
        shares = [
            {"share_id": sid, "state": (states or {}).get(sid, "enabled")}
            for sid in self.agent.shares
        ]
        await self.send(
            protocol.envelope(
                protocol.WELCOME,
                {
                    "protocol": 1,
                    "heartbeat_interval": 3600,
                    "shares": shares,
                    "hints": {},
                },
                reply_to=hello["id"],
            ),
        )
        await task

    async def send(self, message: dict[str, Any] | bytes) -> None:
        await self.transport.inbox.put(
            message if isinstance(message, bytes) else protocol.dumps(message),
        )

    async def wait_for(
        self,
        kind: str,
        reply_to: str | None = None,
        timeout: float = 5,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for message in self.transport.messages(kind):
                if reply_to is None or message.get("reply_to") == reply_to:
                    return message
            if asyncio.get_running_loop().time() > deadline:
                msg = f"no {kind}"
                raise AssertionError(msg)
            self.transport.new_frame.clear()
            try:
                await asyncio.wait_for(self.transport.new_frame.wait(), 0.2)
            except TimeoutError:
                pass

    async def request(
        self,
        kind: str,
        body: dict[str, Any],
        expect: str,
    ) -> dict[str, Any]:
        message = protocol.envelope(kind, body)
        await self.send(message)
        answer = await self.wait_for(expect, reply_to=message["id"])
        return answer["body"]

    async def stop(self) -> None:
        await self.agent.stop()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "share"
    folder.mkdir()
    return folder


@pytest.fixture
def share(root: Path) -> SimShare:
    return SimShare(share_id="s-1", root=root, uploads_allowed=True)


def run(coro):
    return harness.run(coro)


class TestJournal:
    def test_created_modified_moved_deleted(self, share: SimShare, root: Path) -> None:
        (root / "a.pdf").write_bytes(b"a")
        share.refresh()
        start = share.seq
        (root / "b.pdf").write_bytes(b"b")
        (root / "a.pdf").write_bytes(b"a2")
        os.utime(root / "a.pdf", ns=(1, 10**18))
        share.refresh()
        (root / "Sub").mkdir()
        (root / "b.pdf").rename(root / "Sub" / "b.pdf")
        share.refresh()
        (root / "a.pdf").unlink()
        share.refresh()
        kinds = [
            (c["kind"], c["item"]["path"]) for seq, c in share.journal if seq > start
        ]
        assert kinds == [
            ("modified", "/a.pdf"),
            ("created", "/b.pdf"),
            ("moved", "/Sub/b.pdf"),
            ("deleted", "/a.pdf"),
        ]
        moved = next(c for _, c in share.journal if c["kind"] == "moved")
        assert moved["old_path"] == "/b.pdf"

    def test_cursors(self, share: SimShare) -> None:
        share.refresh()
        assert share.parse_cursor(share.cursor) == share.seq
        assert share.parse_cursor("j:other.0") is None
        assert share.parse_cursor("nonsense") is None
        assert share.parse_cursor(f"j:{share.epoch}.{share.seq + 5}") is None

    def test_without_stable_ids(self, root: Path) -> None:
        share = SimShare(share_id="s", root=root, stable_ids=False)
        (root / "a.pdf").write_bytes(b"a")
        share.refresh()
        (root / "a.pdf").rename(root / "b.pdf")
        share.refresh()
        kinds = sorted(c["kind"] for _, c in share.journal[1:])
        assert kinds == ["created", "deleted"]
        assert share.index["/b.pdf"]["file_id"] is None

    def test_resolve_refuses_escapes(self, share: SimShare, root: Path) -> None:
        assert share.resolve("/a/b.pdf") == root / "a" / "b.pdf"
        for bad in ["../x", "/../x", "/a/../../x", "a.pdf", "/C:/x", "/a\\..\\x", None]:
            assert share.resolve(bad) is None


class TestFaultInjection:
    def test_truncated_journal_answers_reset(self, share: SimShare, root: Path) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            (root / "a.pdf").write_bytes(b"a")
            first = await server.request(
                protocol.CHANGES,
                {"share_id": "s-1", "cursor": share.cursor},
                protocol.CHANGES_RESULT,
            )
            server.agent.truncate_journal("s-1")
            second = await server.request(
                protocol.CHANGES,
                {"share_id": "s-1", "cursor": "j:" + share.epoch + ".0"},
                protocol.CHANGES_RESULT,
            )
            await server.stop()
            return first, second

        first, second = run(scenario())
        assert [c["item"]["path"] for c in first["changes"]] == ["/a.pdf"]
        assert second == {
            "changes": [],
            "cursor": None,
            "has_more": False,
            "reset": True,
        }

    def test_changes_paging(self, share: SimShare, root: Path) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            cursor = share.cursor
            for i in range(5):
                (root / f"{i}.pdf").write_bytes(b"x")
            pages = []
            while True:
                body = await server.request(
                    protocol.CHANGES,
                    {"share_id": "s-1", "cursor": cursor, "limit": 2},
                    protocol.CHANGES_RESULT,
                )
                pages.append(len(body["changes"]))
                cursor = body["cursor"]
                if not body["has_more"]:
                    break
            await server.stop()
            return pages

        assert run(scenario()) == [2, 2, 1]

    def test_list_cursor_marks_the_start(self, share: SimShare, root: Path) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            for i in range(3):
                (root / f"{i}.pdf").write_bytes(b"x")
            page1 = await server.request(
                protocol.LIST,
                {"share_id": "s-1", "page_token": None, "page_size": 2},
                protocol.LIST_RESULT,
            )
            (root / "during.pdf").write_bytes(b"x")  # created while listing
            page2 = await server.request(
                protocol.LIST,
                {"share_id": "s-1", "page_token": page1["page_token"], "page_size": 2},
                protocol.LIST_RESULT,
            )
            later = await server.request(
                protocol.CHANGES,
                {"share_id": "s-1", "cursor": page2["cursor"]},
                protocol.CHANGES_RESULT,
            )
            await server.stop()
            return page1, page2, later

        page1, page2, later = run(scenario())
        assert page1["cursor"] is None
        assert page2["page_token"] is None
        assert len(page1["items"]) + len(page2["items"]) == 3
        assert [c["item"]["path"] for c in later["changes"]] == ["/during.pdf"]

    def test_pending_share_is_unknown(self, share: SimShare) -> None:
        async def scenario():
            server = Server([share])
            await server.start(states={"s-1": "pending"})
            body = await server.request(
                protocol.LIST,
                {"share_id": "s-1"},
                protocol.ERROR,
            )
            await server.stop()
            return body

        assert run(scenario())["code"] == protocol.SHARE_UNKNOWN

    def test_busy_and_slow_download_with_credit(
        self,
        share: SimShare,
        root: Path,
    ) -> None:
        content = os.urandom(3 * protocol.MAX_CHUNK)

        async def scenario():
            server = Server([share])
            await server.start()
            (root / "a.pdf").write_bytes(content)
            server.agent.busy_next = 1
            busy = await server.request(
                protocol.DOWNLOAD,
                {"share_id": "s-1", "path": "/a.pdf"},
                protocol.ERROR,
            )
            server.agent.chunk_delay = 0.01
            message = protocol.envelope(
                protocol.DOWNLOAD,
                {"share_id": "s-1", "path": "/a.pdf"},
            )
            # grant only the initial credit and check the agent stops there
            await server.send(message)
            await server.wait_for(protocol.STREAM_START, reply_to=message["id"])
            await asyncio.sleep(0.3)
            first_burst = sum(
                len(c) - protocol.HEADER.size for c in server.transport.chunks()
            )
            await server.send(
                protocol.envelope(
                    protocol.STREAM_CREDIT,
                    {"stream_id": message["id"], "bytes": 10 * protocol.MAX_CHUNK},
                ),
            )
            end = await server.wait_for(protocol.STREAM_END, reply_to=message["id"])
            await server.stop()
            return busy, first_burst, end

        busy, first_burst, end = run(scenario())
        assert busy["code"] == protocol.BUSY
        assert first_burst <= protocol.INITIAL_CREDIT
        assert end["body"]["bytes"] == len(content)
        assert end["body"]["sha256"] == hashlib.sha256(content).hexdigest()

    def test_upload_cancel_removes_temp_and_folders(
        self,
        share: SimShare,
        root: Path,
    ) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            ready = await server.request(
                protocol.UPLOAD,
                {
                    "share_id": "s-1",
                    "folder": "/New/Deep",
                    "name": "a.pdf",
                    "size": 10,
                    "sha256": None,
                },
                protocol.UPLOAD_READY,
            )
            temps = list(root.rglob(".paperless-upload-*"))
            await server.send(
                protocol.envelope(
                    protocol.STREAM_CANCEL,
                    {"stream_id": ready["stream_id"]},
                ),
            )
            await asyncio.sleep(0.1)
            await server.stop()
            return temps

        temps = run(scenario())
        assert len(temps) == 1
        assert not list(root.rglob("*"))

    def test_upload_beyond_credit_is_refused(self, share: SimShare, root: Path) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            message = protocol.envelope(
                protocol.UPLOAD,
                {
                    "share_id": "s-1",
                    "folder": "/",
                    "name": "a.pdf",
                    "size": 5,
                    "sha256": None,
                },
            )
            await server.send(message)
            ready = await server.wait_for(protocol.UPLOAD_READY, reply_to=message["id"])
            stream_id = ready["body"]["stream_id"]
            await server.send(protocol.encode_chunk(stream_id, 1, b"abc"))  # gap in seq
            error = await server.wait_for(protocol.ERROR, reply_to=message["id"])
            await server.stop()
            return error

        assert run(scenario())["body"]["code"] == protocol.INVALID_REQUEST
        assert not list(root.rglob("*"))

    @pytest.mark.parametrize("name", ["..", "a/b.pdf", "a\\b.pdf", ""])
    def test_upload_refuses_bad_names(
        self,
        share: SimShare,
        root: Path,
        name: str,
    ) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            body = await server.request(
                protocol.UPLOAD,
                {"share_id": "s-1", "folder": "/", "name": name, "size": 1},
                protocol.ERROR,
            )
            await server.stop()
            return body

        assert run(scenario())["code"] == protocol.OUTSIDE_SHARE

    def test_upload_not_allowed(self, root: Path) -> None:
        share = SimShare(share_id="s-1", root=root, uploads_allowed=False)

        async def scenario():
            server = Server([share])
            await server.start()
            body = await server.request(
                protocol.UPLOAD,
                {"share_id": "s-1", "folder": "/", "name": "a.pdf", "size": 1},
                protocol.ERROR,
            )
            await server.stop()
            return body

        assert run(scenario())["code"] == protocol.UPLOAD_NOT_ALLOWED

    def test_rotation_and_revocation(self, share: SimShare) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            rotate = protocol.envelope(protocol.ROTATE_TOKEN, {"token": "t2"})
            await server.send(rotate)
            ack = await server.wait_for(protocol.ROTATE_ACK, reply_to=rotate["id"])
            await server.send(protocol.envelope(protocol.REVOKED))
            await asyncio.sleep(0.05)
            await server.stop()
            return ack

        run(scenario())

    def test_unknown_request_type(self, share: SimShare) -> None:
        async def scenario():
            server = Server([share])
            await server.start()
            body = await server.request("delete", {"path": "/a.pdf"}, protocol.ERROR)
            await server.stop()
            return body

        assert run(scenario())["code"] == protocol.INVALID_REQUEST


def test_protocol_frames_roundtrip() -> None:
    stream_id = protocol.new_id()
    frame = protocol.encode_chunk(stream_id, 7, b"payload")
    assert len(frame) == protocol.HEADER.size + 7
    assert protocol.decode_chunk(frame) == (stream_id, 7, b"payload")
    with pytest.raises(ValueError, match="too large"):
        protocol.encode_chunk(stream_id, 0, b"x" * (protocol.MAX_CHUNK + 1))
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_chunk(b"short")


def test_stream_id_of() -> None:
    assert protocol.stream_id_of({"body": {"stream_id": "s"}, "reply_to": "r"}) == "s"
    assert protocol.stream_id_of({"body": {}, "reply_to": "r"}) == "r"
    assert protocol.stream_id_of({"body": {}, "reply_to": None}) is None
