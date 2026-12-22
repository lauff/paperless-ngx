"""``/api/sources/agent/`` endpoints (#89)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.testing.factories import SourceDriveFactory
from sources_windows_agent import presence
from sources_windows_agent import services
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare
from sources_windows_agent.tests.test_services import SHARES

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

pytestmark = pytest.mark.django_db

API = "/api/sources/agent"


def _pair(client: APIClient, code: str, **extra) -> object:
    body = {
        "code": code,
        "device_id": "d-abc",
        "device_name": "MARKUS-PC",
        "agent_version": "1.2.0",
        **extra,
    }
    return client.post(f"{API}/pair/", body, format="json")


class TestPairingCodes:
    def test_admin_creates_code(self, admin_client: APIClient) -> None:
        response = admin_client.post(f"{API}/pairing-codes/")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert len(data["code"]) == 9
        assert data["code"][4] == "-"
        assert data["pair_url"] == f"http://testserver/#pair={data['code']}"
        assert data["used"] is None
        assert data["device"] is None

    def test_pair_url_uses_paperless_url(
        self,
        admin_client: APIClient,
        settings: Settings,
    ) -> None:
        settings.PAPERLESS_URL = "https://paperless.example.com/"
        data = admin_client.post(f"{API}/pairing-codes/").json()
        assert data["pair_url"] == (
            f"https://paperless.example.com/#pair={data['code']}"
        )

    def test_code_is_not_retrievable_later(self, admin_client: APIClient) -> None:
        created = admin_client.post(f"{API}/pairing-codes/").json()
        response = admin_client.get(f"{API}/pairing-codes/{created['id']}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "code" not in data or not data.get("code")
        assert "pair_url" not in data or not data.get("pair_url")

    def test_poll_shows_paired_device(self, admin_client: APIClient) -> None:
        created = admin_client.post(f"{API}/pairing-codes/").json()
        _pair(APIClient(), created["code"])
        data = admin_client.get(f"{API}/pairing-codes/{created['id']}/").json()
        assert data["used"] is not None
        assert data["device"] == AgentDevice.objects.get().pk

    def test_requires_admin(self, user_client: APIClient) -> None:
        assert user_client.post(f"{API}/pairing-codes/").status_code == 403
        assert APIClient().post(f"{API}/pairing-codes/").status_code in {401, 403}

    def test_no_listing(self, admin_client: APIClient) -> None:
        assert admin_client.get(f"{API}/pairing-codes/").status_code == 405


class TestPair:
    def test_pair_returns_token_and_ws_url(self, admin_client: APIClient) -> None:
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        response = _pair(APIClient(), code)
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        device = AgentDevice.objects.get()
        assert data["device"] == device.pk
        assert len(data["device_token"]) == 43
        assert data["ws_url"] == "ws://testserver/ws/sources/agent/"
        assert services.authenticate_token(data["device_token"]) == device

    def test_ws_url_from_https_paperless_url(
        self,
        admin_client: APIClient,
        settings: Settings,
    ) -> None:
        settings.PAPERLESS_URL = "https://paperless.example.com"
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        data = _pair(APIClient(), code).json()
        assert data["ws_url"] == "wss://paperless.example.com/ws/sources/agent/"

    def test_pair_ignores_session_and_csrf(self, admin_client: APIClient) -> None:
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        client = APIClient(enforce_csrf_checks=True)
        assert _pair(client, code).status_code == status.HTTP_201_CREATED

    def test_wrong_code(self, admin_client: APIClient) -> None:
        admin_client.post(f"{API}/pairing-codes/")
        response = _pair(APIClient(), "AAAA-AAAA")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "code" in response.json()
        assert not AgentDevice.objects.exists()

    def test_reused_code(self, admin_client: APIClient) -> None:
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        assert _pair(APIClient(), code).status_code == 201
        assert _pair(APIClient(), code, device_id="d-other").status_code == 400

    @pytest.mark.parametrize(
        "body",
        [
            {"device_id": "bad id with spaces"},
            {"device_id": ""},
            {"device_name": ""},
        ],
    )
    def test_invalid_body(self, admin_client: APIClient, body: dict) -> None:
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        assert _pair(APIClient(), code, **body).status_code == 400

    def test_brute_force_hits_rate_limit(self, admin_client: APIClient) -> None:
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        client = APIClient()
        for _ in range(services.PAIR_FAILURES_PER_MINUTE):
            assert _pair(client, "ZZZZ-ZZZZ").status_code == 400
        response = _pair(client, code)
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert int(response["Retry-After"]) > 0
        assert not AgentDevice.objects.exists()


@pytest.fixture
def device_with_shares(device: AgentDevice) -> AgentDevice:
    services.update_shares(device, SHARES)
    return device


class TestDevices:
    def test_list(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        response = admin_client.get(f"{API}/devices/")
        assert response.status_code == 200
        [data] = response.json()
        assert data["id"] == device_with_shares.pk
        assert data["name"] == "MARKUS-PC"
        assert data["status"] == "offline"
        assert data["online"] is False
        assert data["agent_version"] == "1.0.0"
        assert [s["share_id"] for s in data["shares"]] == ["s-1", "s-2"]
        assert data["shares"][1]["uploads_allowed"] is True
        assert "token_hash" not in data
        assert all("token" not in key for key in data)

    def test_status_online_and_paused(
        self,
        admin_client: APIClient,
        device: AgentDevice,
    ) -> None:
        presence.register(device.pk, "chan")
        assert (
            admin_client.get(f"{API}/devices/{device.pk}/").json()["status"] == "online"
        )
        presence.touch(device.pk, "chan", paused=True)
        data = admin_client.get(f"{API}/devices/{device.pk}/").json()
        assert data["status"] == "paused"
        assert data["paused"] is True

    def test_status_update_required(
        self,
        admin_client: APIClient,
        device: AgentDevice,
    ) -> None:
        AgentDevice.objects.update(update_required=True)
        data = admin_client.get(f"{API}/devices/{device.pk}/").json()
        assert data["status"] == "update_required"

    def test_rename(self, admin_client: APIClient, device: AgentDevice) -> None:
        response = admin_client.patch(
            f"{API}/devices/{device.pk}/",
            {"name": "Office PC", "hostname": "ignored"},
            format="json",
        )
        assert response.status_code == 200
        device.refresh_from_db()
        assert device.account.name == "Office PC"
        assert device.hostname == "MARKUS-PC"

    def test_revoke(
        self,
        admin_client: APIClient,
        paired: services.PairResult,
        django_capture_on_commit_callbacks,
    ) -> None:
        device = paired.device
        with (
            mock.patch.object(presence, "disconnect") as disconnect,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = admin_client.post(f"{API}/devices/{device.pk}/revoke/")
        assert response.status_code == 200
        assert response.json()["status"] == "revoked"
        assert services.authenticate_token(paired.token) is None
        disconnect.assert_called_once_with(device.pk, revoked=True)

    def test_no_delete_or_create(
        self,
        admin_client: APIClient,
        device: AgentDevice,
    ) -> None:
        assert admin_client.delete(f"{API}/devices/{device.pk}/").status_code == 405
        assert admin_client.post(f"{API}/devices/", {}).status_code == 405

    def test_requires_admin(self, user_client: APIClient, device: AgentDevice) -> None:
        assert user_client.get(f"{API}/devices/").status_code == 403
        assert user_client.post(f"{API}/devices/{device.pk}/revoke/").status_code == 403

    def test_device_token_cannot_call_the_api(
        self,
        paired: services.PairResult,
    ) -> None:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {paired.token}")
        assert client.get(f"{API}/devices/").status_code in {401, 403}
        assert client.get("/api/documents/").status_code in {401, 403}


class TestShares:
    def test_list_and_filter(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        data = admin_client.get(f"{API}/shares/").json()
        assert len(data) == 2
        data = admin_client.get(f"{API}/shares/?device={device_with_shares.pk}").json()
        assert len(data) == 2
        assert admin_client.get(f"{API}/shares/?device=999").json() == []
        assert data[0]["state"] == "pending"

    def test_enable_creates_drive(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        response = admin_client.post(
            f"{API}/shares/{share.pk}/enable/",
            {
                "name": "Docs",
                "rules": [
                    {"kind": "include", "expression": "D:\\Documents\\Bills\\**"},
                ],
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["adapter_type"] == "windows_agent"
        assert data["name"] == "Docs"
        assert data["rule_count"] == 1
        drive = SourceDrive.objects.get()
        assert drive.path_rules.get().expression.startswith("/Bills")
        share.refresh_from_db()
        assert share.state == AgentShare.State.ENABLED
        listed = admin_client.get(f"{API}/shares/{share.pk}/").json()
        assert listed["drive"] == drive.pk
        assert listed["drive_name"] == "Docs"
        assert listed["drive_active"] is True

    def test_nothing_is_enabled_or_paired_while_being_removed(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        """Removing a PC with its documents runs in the background (#163)."""
        share = device_with_shares.shares.get(share_id="s-1")
        url = f"{API}/shares/{share.pk}/enable/"
        assert admin_client.post(url, {}, format="json").status_code == 200
        SourceDrive.objects.update(removal_requested_at=timezone.now(), active=False)
        response = admin_client.post(url, {}, format="json")
        assert response.status_code == 409
        assert response.json()["code"] == "removing"
        assert not SourceDrive.objects.get().active

        SourceAccount.objects.update(removal_requested_at=timezone.now())
        other = device_with_shares.shares.get(share_id="s-2")
        response = admin_client.post(
            f"{API}/shares/{other.pk}/enable/",
            {},
            format="json",
        )
        assert response.status_code == 409
        assert admin_client.get(f"{API}/devices/").json()[0]["removing"] is True
        code = admin_client.post(f"{API}/pairing-codes/").json()["code"]
        response = _pair(APIClient(), code, device_id=device_with_shares.device_id)
        assert response.status_code == 409
        assert response.json()["code"] == "removing"

    def test_enable_rejects_rules_outside_share(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        response = admin_client.post(
            f"{API}/shares/{share.pk}/enable/",
            {"rules": [{"kind": "include", "expression": "E:\\Other\\**"}]},
            format="json",
        )
        assert response.status_code == 400
        assert not SourceDrive.objects.exists()

    def test_enable_rejects_used_short_name(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        first, second = device_with_shares.shares.all()
        admin_client.post(f"{API}/shares/{first.pk}/enable/", {"short_name": "pc"})
        response = admin_client.post(
            f"{API}/shares/{second.pk}/enable/",
            {"short_name": "pc"},
        )
        assert response.status_code == 400
        assert "short_name" in response.json()

    def test_enable_rejects_used_name(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        first, second = device_with_shares.shares.all()
        admin_client.post(f"{API}/shares/{first.pk}/enable/", {"name": "Docs"})
        response = admin_client.post(
            f"{API}/shares/{second.pk}/enable/",
            {"name": " docs "},
        )
        assert response.status_code == 400
        assert "name" in response.json()
        assert SourceDrive.objects.count() == 1

    def test_reenable_keeps_own_name(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        admin_client.post(f"{API}/shares/{share.pk}/enable/", {"name": "Docs"})
        admin_client.post(f"{API}/shares/{share.pk}/disable/")
        response = admin_client.post(
            f"{API}/shares/{share.pk}/enable/",
            {"name": "Docs"},
        )
        assert response.status_code == 200, response.json()

    def test_generated_name_is_made_unique(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        expected = f"{share.name} ({device_with_shares.account.name})"
        SourceDriveFactory(name=expected.upper())
        response = admin_client.post(f"{API}/shares/{share.pk}/enable/")
        assert response.status_code == 200, response.json()
        assert response.json()["name"] == f"{expected} (2)"

    def test_enable_locks_only_the_share_row(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        """PostgreSQL refuses FOR UPDATE on the nullable side of the outer
        join to ``drive`` (#153); SQLite ignores FOR UPDATE, so check the
        queryset instead of the database's answer."""
        from django.db.models.query import QuerySet

        locks: list = []
        original = QuerySet._fetch_all

        def spy(qs: QuerySet) -> None:
            if qs.model is AgentShare and qs.query.select_for_update:
                locks.append(qs.query)
            return original(qs)

        share = device_with_shares.shares.get(share_id="s-1")
        with mock.patch.object(QuerySet, "_fetch_all", spy):
            response = admin_client.post(f"{API}/shares/{share.pk}/enable/")
            assert response.status_code == 200, response.json()
            admin_client.post(f"{API}/shares/{share.pk}/disable/")
            response = admin_client.post(f"{API}/shares/{share.pk}/enable/")
            assert response.status_code == 200, response.json()
        joined = [q for q in locks if q.select_related]
        assert joined, "enable_share no longer locks with select_related"
        assert all(q.select_for_update_of == ("self",) for q in joined)

    def test_reenable_keeps_stored_rules(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        rules = [{"kind": "exclude", "expression": "*.tmp"}]
        admin_client.post(
            f"{API}/shares/{share.pk}/enable/",
            {"rules": rules},
            format="json",
        )
        admin_client.post(f"{API}/shares/{share.pk}/disable/")
        response = admin_client.post(f"{API}/shares/{share.pk}/enable/")
        assert response.status_code == 200, response.json()
        drive = SourceDrive.objects.get()
        assert drive.active
        assert list(drive.path_rules.values_list("kind", "expression")) == [
            ("exclude", "*.tmp"),
        ]

    def test_path_test_with_native_path_before_enabling(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        """The add dialog tests ``D:\\...`` paths before the drive exists (#154)."""
        share = device_with_shares.shares.get(share_id="s-1")
        response = admin_client.post(
            "/api/sources/rules/test/",
            {
                "account": device_with_shares.account_id,
                "external_id": share.share_id,
                "path": "D:\\Documents\\Bills\\2026\\a.pdf",
                "rules": [
                    {"kind": "include", "expression": "D:\\Documents\\Bills\\**"},
                    {"kind": "exclude", "expression": "*.tmp"},
                ],
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["path"] == "/Bills/2026/a.pdf"
        assert data["included"] is True
        assert data["rule"] == 0

    def test_preview_before_enabling_is_not_supported(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        response = admin_client.post(
            "/api/sources/drives/preview/",
            {
                "account": device_with_shares.account_id,
                "external_id": share.share_id,
                "rules": [{"kind": "include", "expression": "**"}],
            },
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "preview_not_supported"

    def test_enable_missing_share(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        services.update_shares(device_with_shares, SHARES[:1])
        share = device_with_shares.shares.get(share_id="s-2")
        response = admin_client.post(f"{API}/shares/{share.pk}/enable/")
        assert response.status_code == 409
        assert response.json()["code"] == "share_missing"

    def test_enable_revoked_device(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        services.revoke(device_with_shares)
        share = device_with_shares.shares.first()
        response = admin_client.post(f"{API}/shares/{share.pk}/enable/")
        assert response.status_code == 409
        assert response.json()["code"] == "revoked"

    def test_disable(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        admin_client.post(f"{API}/shares/{share.pk}/enable/")
        response = admin_client.post(f"{API}/shares/{share.pk}/disable/")
        assert response.status_code == 200
        data = response.json()
        assert data["state"] == "disabled"
        assert data["drive_active"] is False
        assert SourceDrive.objects.count() == 1

    def test_shares_are_read_only(
        self,
        admin_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.get(share_id="s-1")
        response = admin_client.patch(
            f"{API}/shares/{share.pk}/",
            {"uploads_allowed": True},
            format="json",
        )
        assert response.status_code == 405
        share.refresh_from_db()
        assert not share.uploads_allowed

    def test_requires_admin(
        self,
        user_client: APIClient,
        device_with_shares: AgentDevice,
    ) -> None:
        share = device_with_shares.shares.first()
        assert user_client.get(f"{API}/shares/").status_code == 403
        assert user_client.post(f"{API}/shares/{share.pk}/enable/").status_code == 403


def test_adapter_listed_in_adapter_types(admin_client: APIClient) -> None:
    data = admin_client.get("/api/sources/adapters/").json()
    entry = next(a for a in data if a["type_key"] == "windows_agent")
    assert entry["display_name"] == "Windows PC"
