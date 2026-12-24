"""Request and stream bridge over the channel layer (#85)."""

from __future__ import annotations

import hashlib
import io
import os
import time
import tracemalloc
from typing import TYPE_CHECKING

import pytest

from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.exceptions import UploadNotSupported
from sources_windows_agent import bridge
from sources_windows_agent import presence
from sources_windows_agent import protocol
from sources_windows_agent import services
from sources_windows_agent.testing import harness

if TYPE_CHECKING:
    from pathlib import Path

    from sources_windows_agent.testing.sim_agent import SimShare

pytestmark = pytest.mark.usefixtures("agent_settings")


def _list(device_pk: int, share_id: str = "s-docs") -> dict:
    return bridge.request(
        device_pk,
        protocol.LIST,
        {"share_id": share_id, "page_token": None, "page_size": 100},
    )


def _download_body(path: str, **extra) -> dict:
    return {"share_id": "s-docs", "path": path, "file_id": None, "range": None, **extra}


@pytest.fixture
def online(connect, sim_share: SimShare, enabled):
    return connect([sim_share])


class TestRequests:
    def test_list(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "a.pdf").write_bytes(b"a")
        (sim_share.root / "Sub").mkdir()
        (sim_share.root / "Sub" / "b.pdf").write_bytes(b"bb")
        harness.run(online.changes_available("s-docs"))  # unrelated notification
        body = _list(pairing.device.pk)
        assert [i["path"] for i in body["items"]] == ["/Sub/b.pdf", "/a.pdf"]
        assert body["cursor"].startswith("j:")

    def test_offline_device_fails_fast(self, pairing: services.PairResult) -> None:
        started = time.monotonic()
        with pytest.raises(SourceUnavailable, match="offline"):
            _list(pairing.device.pk)
        with pytest.raises(SourceUnavailable, match="offline"):
            bridge.download(pairing.device.pk, _download_body("/a.pdf"))
        assert time.monotonic() - started < 1

    def test_failed_download_is_collected_cleanly(
        self,
        pairing: services.PairResult,
    ) -> None:
        """The half-built stream of an offline device is closed by
        ``IOBase.__del__``; that must not raise."""
        import gc
        import sys

        hook_calls: list[object] = []
        old_hook = sys.unraisablehook
        sys.unraisablehook = hook_calls.append
        try:
            with pytest.raises(SourceUnavailable):
                bridge.AgentDownload(pairing.device.pk, _download_body("/a.pdf"))
            gc.collect()
        finally:
            sys.unraisablehook = old_hook
        assert hook_calls == []

    def test_share_not_enabled_is_refused_by_the_server(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        with pytest.raises(SourceUnavailable, match="share_unknown"):
            _list(pairing.device.pk)
        # the request never reached the agent
        assert not any(m["type"] == protocol.LIST for m in agent.received)

    def test_disabled_share_is_refused(
        self,
        online,
        pairing: services.PairResult,
    ) -> None:
        services.disable_share(pairing.device.shares.get())
        with pytest.raises(SourceUnavailable, match="share_unknown"):
            _list(pairing.device.pk)
        assert not any(m["type"] == protocol.LIST for m in online.received)

    def test_timeout_releases_the_request(
        self,
        online,
        pairing: services.PairResult,
        agent_settings,
    ) -> None:
        agent_settings.SOURCES_AGENT_REQUEST_TIMEOUT = 1
        online.ignore.add(protocol.LIST)
        with pytest.raises(SourceUnavailable, match="did not answer"):
            _list(pairing.device.pk)
        online.ignore.clear()
        assert _list(pairing.device.pk)["items"] == []

    def test_paused_agent_gets_no_list_requests(
        self,
        online,
        pairing: services.PairResult,
    ) -> None:
        online.paused = True
        harness.run(online.heartbeat())
        harness.run(_wait_for(lambda: presence.is_paused(pairing.device.pk)))
        with pytest.raises(Throttled):
            _list(pairing.device.pk)

    def test_only_protocol_requests(self, pairing: services.PairResult) -> None:
        for kind in [
            "overwrite",
            "write",
            "rename",
            protocol.DOWNLOAD,
            protocol.UPLOAD,
        ]:
            with pytest.raises(ValueError, match="not a plain request"):
                bridge.request(pairing.device.pk, kind, {})

    def test_consumer_refuses_unknown_types(
        self,
        online,
        pairing: services.PairResult,
    ) -> None:
        """Even a forged channel layer message cannot make the server send
        anything but protocol requests."""

        async def forge() -> dict:
            from channels.layers import get_channel_layer

            layer = get_channel_layer()
            reply = await layer.new_channel()
            message = protocol.envelope(
                "overwrite",
                {"share_id": "s-docs", "path": "/a.pdf"},
            )
            await layer.send(
                presence.channel_for(pairing.device.pk),
                {"type": "agent.request", "message": message, "reply": reply},
            )
            return await layer.receive(reply)

        event = harness.run(forge())
        assert event["message"]["body"]["code"] == protocol.INVALID_REQUEST
        assert not any(m["type"] == "overwrite" for m in online.received)

    def test_connection_lost_during_request(
        self,
        online,
        pairing: services.PairResult,
    ) -> None:
        online.ignore.add(protocol.LIST)

        async def drop_soon():
            import asyncio

            await asyncio.sleep(0.3)
            await online.drop()

        import asyncio

        task = asyncio.run_coroutine_threadsafe(drop_soon(), bridge.LOOP.loop())
        started = time.monotonic()
        with pytest.raises(SourceUnavailable, match=r"lost|offline"):
            _list(pairing.device.pk)
        task.result(5)
        assert time.monotonic() - started < 4


class TestDownload:
    def test_download_bytes_and_metadata(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        content = os.urandom(3 * 1024 * 1024 + 17)
        (sim_share.root / "big.pdf").write_bytes(content)
        with bridge.download(pairing.device.pk, _download_body("/big.pdf")) as stream:
            raw = stream.raw_download
            assert raw.size == len(content)
            assert raw.sha256 == hashlib.sha256(content).hexdigest()
            assert stream.read() == content

    def test_range(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "a.pdf").write_bytes(b"0123456789")
        body = _download_body("/a.pdf", range={"start": 2, "end": 5})
        with bridge.download(pairing.device.pk, body) as stream:
            assert stream.read() == b"2345"

    def test_empty_file(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "empty.pdf").write_bytes(b"")
        with bridge.download(pairing.device.pk, _download_body("/empty.pdf")) as stream:
            assert stream.read() == b""

    def test_not_found(self, online, pairing: services.PairResult) -> None:
        with pytest.raises(ItemNotFound):
            bridge.download(pairing.device.pk, _download_body("/missing.pdf"))

    def test_wrong_file_id(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "a.pdf").write_bytes(b"a")
        with pytest.raises(ItemNotFound):
            bridge.download(pairing.device.pk, _download_body("/a.pdf", file_id="0:0"))

    def test_outside_share(self, online, pairing: services.PairResult) -> None:
        with pytest.raises(bridge.AgentError, match="outside_share"):
            bridge.download(pairing.device.pk, _download_body("/../etc/passwd"))

    def test_busy(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "a.pdf").write_bytes(b"a")
        online.busy_next = 1
        with pytest.raises(Throttled) as info:
            bridge.download(pairing.device.pk, _download_body("/a.pdf"))
        assert info.value.retry_after == 1

    def test_changed_during_download(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "a.pdf").write_bytes(os.urandom(600_000))
        online.chunk_size = 100_000
        online.change_during_download = True
        with (
            bridge.download(pairing.device.pk, _download_body("/a.pdf")) as stream,
            pytest.raises(bridge.StreamChanged),
        ):
            stream.read()

    def test_connection_lost_mid_stream(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "a.pdf").write_bytes(os.urandom(600_000))
        online.chunk_size = 100_000
        online.drop_after_chunks = 2
        with (
            bridge.download(pairing.device.pk, _download_body("/a.pdf")) as stream,
            pytest.raises(SourceUnavailable),
        ):
            stream.read()

    def test_early_close_cancels_on_the_agent(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "big.pdf").write_bytes(os.urandom(5 * 1024 * 1024))
        stream = bridge.download(pairing.device.pk, _download_body("/big.pdf"))
        assert len(stream.read(1000)) == 1000
        stream.close()
        harness.run(
            _wait_for(
                lambda: any(
                    m["type"] == protocol.STREAM_CANCEL for m in online.received
                ),
            ),
        )
        harness.run(_wait_for(lambda: not online._credit))

    def test_parallel_stream_limit(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
        enabled,
    ) -> None:
        connect([sim_share], max_parallel_streams=1)
        (sim_share.root / "big.pdf").write_bytes(os.urandom(3 * 1024 * 1024))
        first = bridge.download(pairing.device.pk, _download_body("/big.pdf"))
        try:
            with pytest.raises(Throttled):
                bridge.download(pairing.device.pk, _download_body("/big.pdf"))
        finally:
            first.close()

    def test_bounded_memory_for_large_files(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        """The consumer reads slowly; the agent must never get far ahead."""
        size = 48 * 1024 * 1024
        path = sim_share.root / "huge.bin"
        with path.open("wb") as handle:
            handle.truncate(size)  # sparse, zeros
        tracemalloc.start()
        try:
            digest = hashlib.sha256()
            total = 0
            with bridge.download(
                pairing.device.pk,
                _download_body("/huge.bin"),
            ) as stream:
                raw = stream.raw_download
                while chunk := stream.read(64 * 1024):
                    digest.update(chunk)
                    total += len(chunk)
                    # never more than the credit window buffered in the bridge
                    assert (
                        len(raw._buffer) <= protocol.INITIAL_CREDIT + protocol.MAX_CHUNK
                    )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert total == size
        assert digest.hexdigest() == hashlib.sha256(b"\0" * size).hexdigest()
        assert peak < 16 * 1024 * 1024, peak


class TestUpload:
    def _upload(
        self,
        pairing,
        data: bytes,
        folder: str = "/Inbox",
        name: str = "scan.pdf",
        **extra,
    ):
        body = {
            "share_id": "s-docs",
            "folder": folder,
            "name": name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            **extra,
        }
        return bridge.upload(pairing.device.pk, body, io.BytesIO(data))

    def test_upload_creates_new_file(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        data = os.urandom(2 * 1024 * 1024 + 5)  # more than the initial credit
        result = self._upload(pairing, data)
        assert result["path"] == "/Inbox/scan.pdf"
        assert (sim_share.root / "Inbox" / "scan.pdf").read_bytes() == data
        assert result["item"]["sha256"] == hashlib.sha256(data).hexdigest()
        assert not _temp_files(sim_share.root)

    def test_name_conflict_never_overwrites(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        (sim_share.root / "scan.pdf").write_bytes(b"existing")
        result = self._upload(pairing, b"new", folder="/")
        assert result["path"] == "/scan (PPL-1).pdf"
        assert (sim_share.root / "scan.pdf").read_bytes() == b"existing"

    def test_upload_not_allowed(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        sim_share.mode = "read_only"
        harness.run(online.shares_changed())
        harness.run(
            _wait_for(lambda: not pairing.device.shares.get().uploads_allowed),
        )
        with pytest.raises(UploadNotSupported):
            self._upload(pairing, b"x")
        assert not any(m["type"] == protocol.UPLOAD for m in online.received)
        assert not (sim_share.root / "Inbox").exists()

    def test_hash_mismatch_leaves_nothing(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        with pytest.raises(bridge.AgentError, match="hash_mismatch"):
            self._upload(pairing, b"data", sha256="0" * 64)
        assert not (sim_share.root / "Inbox").exists()
        assert not _temp_files(sim_share.root)

    def test_short_file_is_aborted(
        self,
        online,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        body = {
            "share_id": "s-docs",
            "folder": "/",
            "name": "a.pdf",
            "size": 100,
            "sha256": None,
        }
        with pytest.raises(SourceUnavailable, match="shorter"):
            bridge.upload(pairing.device.pk, body, io.BytesIO(b"only a bit"))
        harness.run(_wait_for(lambda: not _temp_files(sim_share.root)))
        assert not (sim_share.root / "a.pdf").exists()

    def test_offline(self, pairing: services.PairResult) -> None:
        with pytest.raises(SourceUnavailable):
            self._upload(pairing, b"x")


def _temp_files(root: Path) -> list[Path]:
    return [p for p in root.rglob(".paperless-upload-*")]


async def _wait_for(predicate, timeout: float = 5) -> None:
    import asyncio

    from channels.db import database_sync_to_async

    deadline = asyncio.get_running_loop().time() + timeout
    while not await database_sync_to_async(predicate)():
        if asyncio.get_running_loop().time() > deadline:
            msg = "condition not met"
            raise AssertionError(msg)
        await asyncio.sleep(0.02)
