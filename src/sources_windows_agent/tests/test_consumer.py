"""WebSocket endpoint: authentication, handshake, presence, security (#83, #91)."""

from __future__ import annotations

import datetime
import json
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.utils import timezone

from sources_windows_agent import conf
from sources_windows_agent import presence
from sources_windows_agent import protocol
from sources_windows_agent import services
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare
from sources_windows_agent.testing import harness
from sources_windows_agent.testing.sim_agent import SimShare

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings


async def _attempt(token: str | None, **kwargs) -> tuple[bool, int | None]:
    """Connect and return (accepted, close code or None if still open)."""
    comm = harness.communicator(token, **kwargs)
    accepted, code = await comm.connect(timeout=5)
    if not accepted:
        return False, code
    if await comm.receive_nothing(timeout=0.3):
        await comm.disconnect()
        return True, None
    output = await comm.receive_output(timeout=1)
    assert output["type"] == "websocket.close", output
    return True, output.get("code")


def _device(pairing: services.PairResult) -> AgentDevice:
    return AgentDevice.objects.get(pk=pairing.device.pk)


class TestRefusals:
    def test_valid_token_is_accepted(self, pairing: services.PairResult) -> None:
        assert harness.run(_attempt(pairing.token)) == (True, None)

    @pytest.mark.parametrize("token", [None, "", "not-a-token"])
    def test_invalid_token(
        self,
        pairing: services.PairResult,
        token: str | None,
    ) -> None:
        assert harness.run(_attempt(token)) == (True, protocol.CLOSE_UNAUTHORIZED)

    def test_token_with_other_scheme(self, pairing: services.PairResult) -> None:
        _, code = harness.run(
            _attempt(
                None,
                headers=[(b"authorization", f"Token {pairing.token}".encode())],
            ),
        )
        assert code == protocol.CLOSE_UNAUTHORIZED

    def test_token_in_url_is_not_accepted(self, pairing: services.PairResult) -> None:
        async def attempt():
            from channels.testing import WebsocketCommunicator

            comm = WebsocketCommunicator(
                harness.application(),
                f"{conf.WS_PATH}?token={pairing.token}",
                subprotocols=[conf.SUBPROTOCOL],
            )
            comm.scope["scheme"] = "wss"
            comm.scope["client"] = ("198.51.100.1", 1)
            await comm.connect(timeout=5)
            output = await comm.receive_output(timeout=1)
            return output.get("code")

        assert harness.run(attempt()) == protocol.CLOSE_UNAUTHORIZED

    def test_revoked_token(self, pairing: services.PairResult) -> None:
        services.revoke(pairing.device)
        assert harness.run(_attempt(pairing.token)) == (
            True,
            protocol.CLOSE_UNAUTHORIZED,
        )

    @pytest.mark.parametrize("subprotocols", [[], ["paperless-agent.v2"], ["chat"]])
    def test_missing_subprotocol(
        self,
        pairing: services.PairResult,
        subprotocols,
    ) -> None:
        accepted, _ = harness.run(_attempt(pairing.token, subprotocols=subprotocols))
        assert not accepted

    def test_browser_origin(self, pairing: services.PairResult) -> None:
        accepted, _ = harness.run(
            _attempt(pairing.token, headers=[(b"origin", b"https://evil.example")]),
        )
        assert not accepted

    def test_unencrypted_connection(self, pairing: services.PairResult) -> None:
        assert harness.run(_attempt(pairing.token, scheme="ws")) == (
            True,
            protocol.CLOSE_PROTOCOL_ERROR,
        )

    def test_unencrypted_allowed_for_development(
        self,
        pairing: services.PairResult,
        agent_settings: Settings,
    ) -> None:
        agent_settings.SOURCES_AGENT_ALLOW_INSECURE = True
        assert harness.run(_attempt(pairing.token, scheme="ws")) == (True, None)

    def test_forwarded_proto_from_trusted_proxy(
        self,
        pairing: services.PairResult,
        agent_settings: Settings,
    ) -> None:
        agent_settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        headers = [(b"x-forwarded-proto", b"https")]
        assert harness.run(
            _attempt(
                pairing.token,
                scheme="ws",
                headers=headers,
                client=("10.1.2.3", 1),
            ),
        ) == (True, None)
        # the same header from anyone else is ignored
        assert harness.run(
            _attempt(
                pairing.token,
                scheme="ws",
                headers=headers,
                client=("192.0.2.1", 1),
            ),
        ) == (True, protocol.CLOSE_PROTOCOL_ERROR)

    def test_connection_attempt_limit(
        self,
        pairing: services.PairResult,
        agent_settings: Settings,
    ) -> None:
        agent_settings.SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE = 2
        assert harness.run(_attempt("wrong"))[1] == protocol.CLOSE_UNAUTHORIZED
        assert harness.run(_attempt("wrong"))[1] == protocol.CLOSE_UNAUTHORIZED
        assert (
            harness.run(_attempt(pairing.token))[1] == protocol.CLOSE_TOO_MANY_CONNECTS
        )
        # other clients are not affected
        assert harness.run(_attempt(pairing.token, client=("198.51.100.9", 1))) == (
            True,
            None,
        )


class TestHandshake:
    def test_welcome_and_presence(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        assert agent.welcome["protocol"] == 1
        assert agent.welcome["heartbeat_interval"] == 30
        assert agent.share_states == {"s-docs": "pending"}
        assert presence.is_online(pairing.device.pk)
        device = _device(pairing)
        assert device.online
        assert device.connected_since is not None
        assert device.os == "Simulated Windows"
        assert device.agent_version == "0.0.0-sim"
        assert device.protocol_version == 1
        share = device.shares.get()
        assert share.state == AgentShare.State.PENDING
        assert share.uploads_allowed
        assert share.native_root == "D:\\Documents"

    def test_welcome_lists_enabled_share_with_hints(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
        enabled,
    ) -> None:
        from sources import services as source_services

        source_services.replace_rules(
            enabled,
            [{"kind": "exclude", "expression": "**/*.mp4"}],
        )
        agent = connect([sim_share])
        [entry] = agent.welcome["shares"]
        assert entry == {
            "share_id": "s-docs",
            "state": "enabled",
            "drive_id": enabled.pk,
            "mode": "upload_only",
        }
        assert agent.hints == {"s-docs": {"exclude": ["**/*.mp4"]}}

    def test_unsupported_protocol(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        with pytest.raises(ConnectionError, match="4426"):
            connect([sim_share], protocols=(2,))
        device = _device(pairing)
        assert device.update_required
        assert not presence.is_online(device.pk)
        # a later agent update clears the flag
        connect([sim_share])
        assert not _device(pairing).update_required

    def test_message_before_hello(self, pairing: services.PairResult) -> None:
        async def attempt():
            comm = harness.communicator(pairing.token)
            await comm.connect(timeout=5)
            await comm.send_to(
                text_data=protocol.dumps(protocol.envelope(protocol.HEARTBEAT)),
            )
            return (await comm.receive_output(timeout=2)).get("code")

        assert harness.run(attempt()) == protocol.CLOSE_PROTOCOL_ERROR

    @pytest.mark.parametrize(
        "frame",
        [
            "not json",
            "[]",
            json.dumps({"v": 2, "type": "heartbeat", "id": "x", "body": {}}),
            json.dumps({"v": 1, "type": "heartbeat", "body": {}}),
            json.dumps({"v": 1, "type": "heartbeat", "id": "x", "body": []}),
            "x" * (protocol.MAX_TEXT_BYTES + 1),
            b"\x00" * 10,
        ],
    )
    def test_protocol_violations_close_4400(
        self,
        connect,
        sim_share: SimShare,
        frame: str | bytes,
    ) -> None:
        agent = connect([sim_share])
        harness.run(agent.send_raw(frame))
        harness.run(agent.closed.wait(), timeout=5)
        assert agent.transport.close_code == protocol.CLOSE_PROTOCOL_ERROR

    def test_second_hello_is_a_violation(self, connect, sim_share: SimShare) -> None:
        agent = connect([sim_share])
        harness.run(agent.send(protocol.envelope(protocol.HELLO, {"protocol": [1]})))
        harness.run(agent.closed.wait(), timeout=5)
        assert agent.transport.close_code == protocol.CLOSE_PROTOCOL_ERROR

    def test_hello_timeout(self, pairing: services.PairResult) -> None:
        async def attempt():
            comm = harness.communicator(pairing.token)
            await comm.connect(timeout=5)
            return (await comm.receive_output(timeout=3)).get("code")

        with mock.patch("sources_windows_agent.consumer.HELLO_TIMEOUT", 0.2):
            assert harness.run(attempt()) == protocol.CLOSE_PROTOCOL_ERROR


class TestPresence:
    def test_heartbeat(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        agent.paused = True
        agent.received.clear()  # drop the ack of the harness' settle heartbeat
        harness.run(agent.heartbeat())
        harness.run(
            _until(lambda: any(m["type"] == "heartbeat_ack" for m in agent.received)),
        )
        assert presence.is_paused(pairing.device.pk)
        device = _device(pairing)
        assert device.paused
        assert device.stats == {"queued_changes": 0, "hashing_pending": 0}

    def test_disconnect_marks_offline(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        harness.run(agent.stop())
        harness.run(_until(lambda: not _device(pairing).online))
        assert not presence.is_online(pairing.device.pk)
        assert _device(pairing).last_seen is not None

    def test_reconnect_replaces_old_connection(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        first = connect([sim_share])
        old_channel = presence.channel_for(pairing.device.pk)
        second = connect([sim_share])
        harness.run(first.closed.wait(), timeout=5)
        assert first.transport.close_code == protocol.CLOSE_REPLACED
        assert presence.channel_for(pairing.device.pk) not in {None, old_channel}
        # the old connection's teardown keeps the new registration
        assert presence.is_online(pairing.device.pk)
        assert _device(pairing).online
        assert not second.closed.is_set()

    def test_missed_heartbeats(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        with mock.patch.object(conf, "heartbeat_interval", return_value=0.1):
            agent = connect([sim_share], heartbeat_interval=3600)
            agent.heartbeats = False
            harness.run(agent.closed.wait(), timeout=5)
        harness.run(_until(lambda: not _device(pairing).online))
        assert not presence.is_online(pairing.device.pk)

    def test_heartbeats_keep_connection(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        with mock.patch.object(conf, "heartbeat_interval", return_value=0.1):
            agent = connect([sim_share], heartbeat_interval=0.05)
            harness.run(_sleep(0.6))
            assert not agent.closed.is_set()

    def test_presence_expires_without_heartbeat(
        self,
        pairing: services.PairResult,
    ) -> None:
        presence.register(pairing.device.pk, "chan")
        with mock.patch("sources_windows_agent.presence.cache") as cache:
            cache.get.return_value = None
            assert not presence.is_online(pairing.device.pk)

    def test_shares_changed(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
        tmp_path,
    ) -> None:
        agent = connect([sim_share])
        other = tmp_path / "other"
        other.mkdir()
        agent.shares["s-new"] = SimShare(share_id="s-new", root=other, name="New")
        harness.run(agent.shares_changed())
        harness.run(
            _until(lambda: any(m["type"] == "shares_state" for m in agent.received)),
        )
        assert agent.share_states == {"s-docs": "pending", "s-new": "pending"}
        assert _device(pairing).shares.count() == 2

    def test_enable_and_disable_are_pushed_to_the_agent(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        assert agent.share_states == {"s-docs": "pending"}
        share = _device(pairing).shares.get(share_id="s-docs")
        services.enable_share(share, rules=[])
        harness.run(_until(lambda: agent.share_states == {"s-docs": "enabled"}))
        pushed = [m for m in agent.received if m["type"] == "shares_state"]
        assert pushed
        assert "reply_to" not in pushed[-1] or not pushed[-1]["reply_to"]
        services.disable_share(share)
        harness.run(_until(lambda: agent.share_states == {"s-docs": "disabled"}))

    def test_push_to_offline_device_is_a_no_op(
        self,
        pairing: services.PairResult,
    ) -> None:
        with mock.patch.object(presence, "get_channel_layer") as layer:
            presence.push_states(pairing.device.pk)
        layer.assert_not_called()


class TestRevocationAndRotation:
    def test_deleting_the_account_closes_connection(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        pairing.device.account.delete()
        harness.run(_until(lambda: agent.closed.is_set()))
        assert agent.revoked
        assert not presence.is_online(pairing.device.pk)

    def test_revoke_closes_connection(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        agent = connect([sim_share])
        services.revoke(pairing.device)  # transactional_db: on_commit runs at once
        harness.run(agent.closed.wait(), timeout=5)
        assert agent.transport.close_code == protocol.CLOSE_UNAUTHORIZED
        assert agent.revoked
        assert not presence.is_online(pairing.device.pk)

    def test_rotation_on_connect(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        AgentDevice.objects.filter(pk=pairing.device.pk).update(
            token_created=timezone.now() - datetime.timedelta(days=31),
        )
        agent = connect([sim_share])
        harness.run(
            _until(lambda: agent.tokens and _device(pairing).previous_token_hash == ""),
        )
        [new_token] = agent.tokens
        assert services.authenticate_token(new_token) == pairing.device
        assert services.authenticate_token(pairing.token) is None
        rotate = next(m for m in agent.received if m["type"] == "rotate_token")
        assert "old_valid_until" in rotate["body"]

    def test_rotation_survives_disconnect_before_ack(
        self,
        connect,
        pairing: services.PairResult,
        sim_share: SimShare,
    ) -> None:
        AgentDevice.objects.filter(pk=pairing.device.pk).update(
            token_created=timezone.now() - datetime.timedelta(days=31),
        )
        # set before connecting: rotate_token follows welcome immediately
        first = connect([sim_share], rotate_ack=False)
        # the new token never reached the agent's storage: it drops
        harness.run(_until(lambda: len(first.tokens) == 1))
        lost_token = first.tokens[0]
        harness.run(first.drop())
        # it reconnects with its old token, which is still accepted …
        second = connect([sim_share], token=pairing.token)
        harness.run(_until(lambda: len(second.tokens) == 1))
        # … and gets a fresh token; the old one stays valid until the ack
        harness.run(_until(lambda: _device(pairing).previous_token_hash == ""))
        assert services.authenticate_token(second.tokens[0]) == pairing.device
        assert services.authenticate_token(pairing.token) is None
        assert services.authenticate_token(lost_token) is None


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


async def _until(predicate, timeout: float = 5) -> None:
    import asyncio

    from channels.db import database_sync_to_async

    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if await database_sync_to_async(predicate)():
            return
        if asyncio.get_running_loop().time() > deadline:
            msg = "condition not met"
            raise AssertionError(msg)
        await asyncio.sleep(0.02)


pytestmark = pytest.mark.usefixtures("agent_settings")
