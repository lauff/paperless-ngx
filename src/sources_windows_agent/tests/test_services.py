"""Pairing, authentication, rotation, revocation and shares (#82, #89)."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.utils import timezone

from paperless_testing.factories import UserFactory
from sources.models import PathRule
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.registry import registry
from sources_windows_agent import presence
from sources_windows_agent import protocol
from sources_windows_agent import services
from sources_windows_agent import tokens
from sources_windows_agent.adapter import WindowsAgentAdapter
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare
from sources_windows_agent.models import PairingCode

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from pytest_django.fixtures import Settings

pytestmark = pytest.mark.django_db

SHARES = [
    {
        "share_id": "s-1",
        "name": "Documents",
        "native_root": "D:\\Documents",
        "file_system": "NTFS",
        "uploads_allowed": False,
    },
    {
        "share_id": "s-2",
        "name": "Scans",
        "native_root": "D:\\Scans",
        "file_system": "NTFS",
        "uploads_allowed": True,
    },
]


def test_adapter_is_registered() -> None:
    assert registry.get("windows_agent") is WindowsAgentAdapter


class TestPairingCodes:
    def test_code_is_stored_hashed(self, admin_user: User) -> None:
        new = services.create_pairing_code(admin_user)
        record = PairingCode.objects.get()
        assert record.code_hash == tokens.hash_secret(new.code)
        assert new.code not in record.code_hash
        assert new.display == f"{new.code[:4]}-{new.code[4:]}"
        assert record.is_valid
        lifetime = record.expires - record.created
        assert (
            datetime.timedelta(minutes=9) < lifetime <= datetime.timedelta(minutes=10)
        )

    def test_lifetime_setting(self, admin_user: User, settings: Settings) -> None:
        settings.SOURCES_AGENT_PAIRING_CODE_MINUTES = 2
        record = services.create_pairing_code(admin_user).record
        assert record.expires - record.created <= datetime.timedelta(minutes=2)

    def test_old_codes_are_purged(self, admin_user: User) -> None:
        old = services.create_pairing_code(admin_user).record
        PairingCode.objects.filter(pk=old.pk).update(
            expires=timezone.now() - datetime.timedelta(days=2),
        )
        services.create_pairing_code(admin_user)
        assert not PairingCode.objects.filter(pk=old.pk).exists()


class TestPair:
    def test_pair_creates_account_and_device(self, admin_user: User) -> None:
        code = services.create_pairing_code(admin_user)
        result = services.pair(
            code=code.display.lower(),
            device_id="d-1",
            device_name="MARKUS-PC",
            agent_version="1.2.0",
        )
        assert result.created
        device = AgentDevice.objects.get()
        assert device.account.adapter_type == "windows_agent"
        assert device.account.name == "MARKUS-PC"
        assert device.account.owner == admin_user
        assert device.hostname == "MARKUS-PC"
        assert device.agent_version == "1.2.0"
        assert device.token_hash == tokens.hash_secret(result.token)
        assert result.token not in device.token_hash
        record = PairingCode.objects.get()
        assert record.used is not None
        assert record.device == device

    def test_code_is_single_use(self, admin_user: User) -> None:
        code = services.create_pairing_code(admin_user)
        services.pair(code=code.code, device_id="d-1", device_name="A")
        with pytest.raises(services.PairingError):
            services.pair(code=code.code, device_id="d-2", device_name="B")
        assert AgentDevice.objects.count() == 1

    def test_expired_code(self, admin_user: User) -> None:
        code = services.create_pairing_code(admin_user)
        PairingCode.objects.update(
            expires=timezone.now() - datetime.timedelta(seconds=1),
        )
        with pytest.raises(services.PairingError):
            services.pair(code=code.code, device_id="d-1", device_name="A")
        assert not AgentDevice.objects.exists()

    @pytest.mark.parametrize("code", ["WRONG123", "XXXX", "ABCD-EFGU", ""])
    def test_wrong_code(self, admin_user: User, code: str) -> None:
        services.create_pairing_code(admin_user)
        with pytest.raises(services.PairingError):
            services.pair(code=code, device_id="d-1", device_name="A")

    def test_wrong_codes_hit_the_rate_limit(self, admin_user: User) -> None:
        code = services.create_pairing_code(admin_user)
        for _ in range(services.PAIR_FAILURES_PER_MINUTE):
            with pytest.raises(services.PairingError):
                services.pair(
                    code="ZZZZZZZZ",
                    device_id="d",
                    device_name="A",
                    ip="1.2.3.4",
                )
        with pytest.raises(services.PairingRateLimited) as info:
            services.pair(code=code.code, device_id="d", device_name="A", ip="1.2.3.4")
        assert 0 < info.value.retry_after <= 60
        # other clients are not affected
        services.pair(code=code.code, device_id="d", device_name="A", ip="5.6.7.8")

    def test_hourly_limit(self, admin_user: User) -> None:
        with mock.patch.object(services, "PAIR_FAILURES_PER_MINUTE", 1000):
            for _ in range(services.PAIR_FAILURES_PER_HOUR):
                with pytest.raises(services.PairingError):
                    services.pair(
                        code="ZZZZZZZZ",
                        device_id="d",
                        device_name="A",
                        ip="ip",
                    )
            with pytest.raises(services.PairingRateLimited):
                services.pair(code="ZZZZZZZZ", device_id="d", device_name="A", ip="ip")

    def test_repairing_keeps_account_and_shares(
        self,
        admin_user: User,
        paired: services.PairResult,
    ) -> None:
        device = paired.device
        services.update_shares(device, SHARES)
        drive = services.enable_share(device.shares.get(share_id="s-1"))
        services.revoke(device)
        code = services.create_pairing_code(UserFactory.create(is_staff=True))
        again = services.pair(
            code=code.code,
            device_id=device.device_id,
            device_name="NEW-NAME",
        )
        assert not again.created
        assert again.device.pk == device.pk
        assert again.device.account_id == device.account_id
        assert again.device.revoked is None
        assert again.device.hostname == "NEW-NAME"
        # account owner and display name stay
        assert again.device.account.owner == admin_user
        assert again.device.account.name == "MARKUS-PC"
        assert services.authenticate_token(again.token) == device
        assert services.authenticate_token(paired.token) is None
        assert SourceDrive.objects.filter(pk=drive.pk).exists()

    def test_repairing_resets_account_status(
        self,
        admin_user: User,
        device: AgentDevice,
    ) -> None:
        SourceAccount.objects.filter(pk=device.account_id).update(
            status=SourceAccount.Status.ERROR,
        )
        code = services.create_pairing_code(admin_user)
        services.pair(code=code.code, device_id=device.device_id, device_name="X")
        device.account.refresh_from_db()
        assert device.account.status == SourceAccount.Status.OK


class TestAuthentication:
    def test_valid_token(self, paired: services.PairResult) -> None:
        assert services.authenticate_token(paired.token) == paired.device

    @pytest.mark.parametrize("token", ["", "nope", "x" * 600])
    def test_invalid_token(self, paired: services.PairResult, token: str) -> None:
        assert services.authenticate_token(token) is None

    def test_revoked_device(self, paired: services.PairResult) -> None:
        services.revoke(paired.device)
        assert services.authenticate_token(paired.token) is None
        device = AgentDevice.objects.get()
        assert device.is_revoked
        assert device.revoked is not None

    def test_rotation_keeps_old_token_until_ack(
        self,
        paired: services.PairResult,
    ) -> None:
        device = paired.device
        new, valid_until = services.begin_rotation(
            device,
            grace=datetime.timedelta(minutes=10),
        )
        assert new != paired.token
        assert valid_until > timezone.now()
        # disconnect between rotate_token and rotate_ack: both tokens work
        assert services.authenticate_token(new) == device
        assert services.authenticate_token(paired.token) == device
        services.finish_rotation(device)
        assert services.authenticate_token(new) == device
        assert services.authenticate_token(paired.token) is None

    def test_old_token_expires(self, paired: services.PairResult) -> None:
        services.begin_rotation(paired.device, grace=datetime.timedelta(minutes=10))
        AgentDevice.objects.update(
            previous_token_valid_until=timezone.now() - datetime.timedelta(seconds=1),
        )
        assert services.authenticate_token(paired.token) is None

    def test_rotation_due(self, device: AgentDevice, settings: Settings) -> None:
        assert not services.rotation_due(device)
        AgentDevice.objects.update(
            token_created=timezone.now() - datetime.timedelta(days=31),
        )
        device.refresh_from_db()
        assert services.rotation_due(device)
        settings.SOURCES_AGENT_TOKEN_ROTATION_DAYS = 0
        assert not services.rotation_due(device)

    def test_revoke_closes_the_connection(
        self,
        device: AgentDevice,
        django_capture_on_commit_callbacks,
    ) -> None:
        presence.register(device.pk, "chan-1")
        with (
            mock.patch.object(presence, "send_close") as send_close,
            django_capture_on_commit_callbacks(execute=True),
        ):
            services.revoke(device)
        send_close.assert_called_once_with(
            "chan-1",
            protocol.CLOSE_UNAUTHORIZED,
            revoked=True,
        )
        assert not presence.is_online(device.pk)


class TestShares:
    def test_new_shares_are_pending(self, device: AgentDevice) -> None:
        shares = services.update_shares(device, SHARES)
        assert [s.share_id for s in shares] == ["s-1", "s-2"]
        assert {s.state for s in shares} == {AgentShare.State.PENDING}
        scans = device.shares.get(share_id="s-2")
        assert scans.uploads_allowed
        assert scans.native_root == "D:\\Scans"
        assert not SourceDrive.objects.exists()

    def test_update_changes_flags_and_marks_missing(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        changed = [{**SHARES[0], "uploads_allowed": True, "name": "Docs"}]
        services.update_shares(device, changed)
        docs = device.shares.get(share_id="s-1")
        assert docs.uploads_allowed
        assert docs.name == "Docs"
        assert not device.shares.get(share_id="s-2").present
        services.update_shares(device, SHARES)
        assert device.shares.get(share_id="s-2").present

    def test_setting_on_the_pc_decides_the_mode(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        docs = services.enable_share(device.shares.get(share_id="s-1"))
        scans = services.enable_share(device.shares.get(share_id="s-2"))
        assert docs.mode == SourceDrive.Mode.READ_ONLY
        assert scans.mode == SourceDrive.Mode.UPLOAD_ONLY
        assert services.share_access(device.pk, "s-2").uploads_allowed
        flipped = [
            {**share, "uploads_allowed": not share["uploads_allowed"]}
            for share in SHARES
        ]
        services.update_shares(device, flipped)
        docs.refresh_from_db()
        scans.refresh_from_db()
        assert docs.mode == SourceDrive.Mode.UPLOAD_ONLY
        assert scans.mode == SourceDrive.Mode.READ_ONLY

    def test_read_only_after_the_update(self, device: AgentDevice) -> None:
        """Uploads were off on the server: the unchanged report keeps it so."""
        services.update_shares(device, SHARES)
        scans = services.enable_share(device.shares.get(share_id="s-2"))
        SourceDrive.objects.update(mode=SourceDrive.Mode.READ_ONLY)
        services.update_shares(device, SHARES)
        scans.refresh_from_db()
        assert scans.mode == SourceDrive.Mode.READ_ONLY
        assert not services.share_access(device.pk, "s-2").uploads_allowed
        assert not scans.get_adapter().can_upload()

    @pytest.mark.parametrize(
        ("reported", "expected"),
        [
            ("read_only", "read_only"),
            ("upload_only", "upload_only"),
            ("move_rename", "move_rename"),
            # an agent that does not delete files of documents yet (#194)
            ("move_rename_delete", "move_rename"),
            # a newer agent: the setting old agents have counts
            ("something_new", "upload_only"),
            (["move_rename"], "upload_only"),
        ],
    )
    def test_reported_mode(
        self,
        device: AgentDevice,
        reported: object,
        expected: str,
    ) -> None:
        entry = {
            **SHARES[1],
            "mode": reported,
            "uploads_allowed": reported != "read_only",
        }
        services.update_shares(device, [SHARES[1]])
        scans = services.enable_share(device.shares.get())
        services.update_shares(device, [entry])
        scans.refresh_from_db()
        assert scans.mode == expected
        assert services.share_states(device)[0]["mode"] == expected
        access = services.share_access(device.pk, "s-2")
        assert access.uploads_allowed == (expected != "read_only")
        assert access.may_move == (expected == "move_rename")

    def test_deleting(self, device: AgentDevice) -> None:
        entry = {**SHARES[0], "mode": "move_rename_delete", "recycle_bin": True}
        hello = {"features": ["move", "delete"], "shares": [entry]}
        services.mark_connected(device, hello)
        share = device.shares.get()
        drive = services.enable_share(share)
        assert drive.mode == SourceDrive.Mode.MOVE_RENAME_DELETE
        assert share.recycle_bin is True
        access = services.share_access(device.pk, share.share_id)
        assert access.uploads_allowed
        assert access.may_move
        assert access.may_delete
        # an older version of the agent was installed again
        services.mark_connected(device, {"features": "x", "shares": [entry]})
        drive.refresh_from_db()
        assert drive.mode == SourceDrive.Mode.MOVE_RENAME
        assert not services.share_access(device.pk, share.share_id).may_delete

    def test_new_folder_gets_the_mode_of_the_pc(self, device: AgentDevice) -> None:
        services.update_shares(device, [{**SHARES[0], "mode": "move_rename"}])
        assert "mode" not in services.share_states(device)[0]
        drive = services.enable_share(device.shares.get())
        assert drive.mode == SourceDrive.Mode.MOVE_RENAME

    def test_uploads_allowed_must_be_true(self, device: AgentDevice) -> None:
        services.update_shares(device, [{**SHARES[0], "uploads_allowed": "yes"}])
        assert not device.shares.get().uploads_allowed

    def test_ignores_entries_without_id_and_duplicates(
        self,
        device: AgentDevice,
    ) -> None:
        services.update_shares(device, [{"name": "x"}, SHARES[0], SHARES[0]])
        assert device.shares.count() == 1

    def test_enable_creates_exactly_one_drive(
        self,
        device: AgentDevice,
        django_capture_on_commit_callbacks,
    ) -> None:
        services.update_shares(device, SHARES)
        share = device.shares.get(share_id="s-1")
        with mock.patch("sources.services.queue_sync") as queue_sync:
            drive = services.enable_share(share)
            again = services.enable_share(share)
        assert again == drive
        assert SourceDrive.objects.count() == 1
        assert queue_sync.call_count == 2
        assert drive.account == device.account
        assert drive.external_id == "s-1"
        assert drive.root_path == "/"
        assert drive.name == "Documents (MARKUS-PC)"
        assert drive.short_name == "documents-markus-pc"
        assert drive.path_rules.exists()
        assert drive.sync_state is not None
        share.refresh_from_db()
        assert share.state == AgentShare.State.ENABLED
        assert share.drive == drive
        assert isinstance(drive.get_adapter(), WindowsAgentAdapter)

    def test_enable_with_rules_and_names(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        drive = services.enable_share(
            device.shares.get(share_id="s-1"),
            name="Docs",
            short_name="docs",
            rules=[{"kind": "exclude", "expression": "D:\\Documents\\Private\\**"}],
        )
        assert drive.name == "Docs"
        assert drive.short_name == "docs"
        rule = drive.path_rules.get()
        assert rule.kind == PathRule.Kind.EXCLUDE
        assert rule.original == "D:\\Documents\\Private\\**"
        assert rule.expression.startswith("/Private")

    def test_disable_keeps_drive(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        share = device.shares.get(share_id="s-1")
        drive = services.enable_share(share)
        services.disable_share(share)
        drive.refresh_from_db()
        assert not drive.active
        share.refresh_from_db()
        assert share.state == AgentShare.State.DISABLED
        # enabling again reactivates the same drive
        assert services.enable_share(share) == drive
        drive.refresh_from_db()
        assert drive.active

    def test_disable_pending_share(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        share = device.shares.get(share_id="s-1")
        services.disable_share(share)
        share.refresh_from_db()
        assert share.state == AgentShare.State.DISABLED
        assert not SourceDrive.objects.exists()

    def test_missing_share_cannot_be_enabled(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        services.update_shares(device, SHARES[:1])
        with pytest.raises(services.ShareMissing):
            services.enable_share(device.shares.get(share_id="s-2"))

    def test_deleting_the_drive_disables_the_share(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        share = device.shares.get(share_id="s-1")
        services.enable_share(share).delete()
        share.refresh_from_db()
        assert share.drive is None
        assert share.state == AgentShare.State.DISABLED
        # and can be enabled again with a new drive
        assert services.enable_share(share).pk is not None

    def test_deleting_the_account_removes_device(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        services.enable_share(device.shares.get(share_id="s-1"))
        device.account.delete()
        assert not AgentDevice.objects.exists()
        assert not AgentShare.objects.exists()

    def test_share_for_drive(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        share = device.shares.get(share_id="s-1")
        drive = services.enable_share(share)
        assert services.share_for_drive(drive) == share
        assert services.share_for_drive(SourceDrive()) is None

    def test_adapter_translates_native_rules(self, device: AgentDevice) -> None:
        services.update_shares(device, SHARES)
        drive = services.enable_share(device.shares.get(share_id="s-1"))
        adapter = drive.get_adapter()
        assert adapter.native_to_source_path("D:\\Documents\\A\\*.pdf") == "/A/*.pdf"
        assert adapter.native_to_source_path("*.pdf") is None
        with pytest.raises(ValueError, match="outside"):
            adapter.native_to_source_path("E:\\x")


def test_reprs_do_not_leak_hashes(device: AgentDevice) -> None:
    assert device.token_hash not in repr(device)
    assert str(device) == "MARKUS-PC"
