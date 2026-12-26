"""REST endpoints under ``/api/sources/`` (#53)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from unittest import mock
from urllib.parse import parse_qs
from urllib.parse import urlparse

import pytest
from rest_framework import status

from documents.models import Document
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import services
from sources.adapters import Capabilities
from sources.adapters import KnownPaths
from sources.adapters import SourceAdapter
from sources.connect import AccountInfo
from sources.connect import AuthStart
from sources.connect import AvailableDrive
from sources.connect import FolderEntry
from sources.exceptions import AuthExpired
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PhotoCheckExemption
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.operations import BLOCKED_OPERATIONS
from sources.registry import registry
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import IgnoredItemFactory
from sources.testing.factories import PathRuleFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db

API = "/api/sources"


class ApiDummyAdapter(DummyAdapter):
    """Dummy adapter with one backend per drive external ID."""

    type_key = "dummy-api"
    display_name = "Dummy API"
    backends: dict[str, DummyBackend] = {}
    fail: Exception | None = None

    @property
    def backend(self) -> DummyBackend:
        return self.backends.setdefault(self.drive.external_id, DummyBackend())

    def list_paths(self, limit: int | None = None):
        if type(self).fail is not None:
            raise type(self).fail
        return super().list_paths(limit)

    def web_url(self, item) -> str | None:
        return f"https://example.test/open{item.path}"

    def native_to_source_path(self, native: str) -> str | None:
        prefix = "dummy://root"
        if native.startswith(prefix):
            return native[len(prefix) :] or "/"
        return None


class NoPreviewAdapter(DummyAdapter):
    type_key = "dummy-nopreview"
    display_name = "No preview"
    capabilities = Capabilities(stable_ids=True)
    list_paths = SourceAdapter.list_paths


class OAuthDummyAdapter(DummyAdapter):
    """Adapter with a fake browser sign-in."""

    type_key = "dummy-oauth"
    display_name = "Dummy OAuth"
    capabilities = Capabilities(stable_ids=True, interactive_auth=True)
    calls: list[tuple[str, dict[str, Any]]] = []
    finish_error: Exception | None = None
    discovery_error: Exception | None = None

    @classmethod
    def start_auth(
        cls,
        *,
        redirect_uri: str,
        state: str,
        kind: str | None = None,
        write: bool = False,
    ):
        cls.calls.append(
            ("start", {"redirect_uri": redirect_uri, "kind": kind, "write": write}),
        )
        return AuthStart(
            authorize_url=f"https://login.test/authorize?state={state}",
            session_data={"verifier": "v-123", "kind": kind},
        )

    @classmethod
    def finish_auth(cls, *, redirect_uri: str, params, session_data):
        cls.calls.append(("finish", {"params": params, "session": session_data}))
        if cls.finish_error is not None:
            raise cls.finish_error
        return AccountInfo(
            name="Markus OneDrive",
            kind=session_data.get("kind") or "personal",
            tenant_id="tenant-1",
            username="markus@example.test",
            credentials={"refresh_token": "rt-" + params.get("code", "")},
        )

    @classmethod
    def admin_consent_url(
        cls,
        *,
        redirect_uri: str,
        state: str,
        tenant: str,
        write: bool = False,
    ) -> str:
        cls.calls.append(("consent", {"write": write}))
        return f"https://login.test/{tenant}/adminconsent?state={state}"

    @classmethod
    def list_available_drives(cls, account, *, search=None):
        if cls.discovery_error is not None:
            raise cls.discovery_error
        drives = [
            AvailableDrive("b!personal", "OneDrive", "onedrive", "https://od.test"),
            AvailableDrive("b!lib", "Documents", "sharepoint", "", "Team site"),
        ]
        if search:
            drives = [d for d in drives if search.lower() in d.name.lower()]
        return drives

    @classmethod
    def list_folders(cls, account, drive_external_id: str, path: str = "/"):
        if cls.discovery_error is not None:
            raise cls.discovery_error
        if path == "/bad":
            msg = "no such folder"
            raise ValueError(msg)
        base = path.rstrip("/")
        return [
            FolderEntry("Scans", f"{base}/Scans"),
            FolderEntry("Tax", f"{base}/Tax"),
        ]


@pytest.fixture(autouse=True)
def _adapters(settings: Settings, tmp_path) -> Iterator[None]:
    settings.DATA_DIR = tmp_path / "data"
    settings.SOURCES_ENABLED = True
    ApiDummyAdapter.backends = {}
    ApiDummyAdapter.fail = None
    OAuthDummyAdapter.calls = []
    OAuthDummyAdapter.finish_error = None
    OAuthDummyAdapter.discovery_error = None
    for cls in (ApiDummyAdapter, NoPreviewAdapter, OAuthDummyAdapter):
        registry.register(cls)
    yield
    for cls in (ApiDummyAdapter, NoPreviewAdapter, OAuthDummyAdapter):
        registry.unregister(cls.type_key)


@pytest.fixture
def queued() -> Iterator[mock.MagicMock]:
    """Capture queued syncs (sent on commit) instead of reaching a broker."""
    with mock.patch("sources.tasks.sync_drive.apply_async") as apply_async:
        yield apply_async


@pytest.fixture
def account() -> SourceAccount:
    return SourceAccountFactory(adapter_type=ApiDummyAdapter.type_key, name="Dummy")


def make_drive(account: SourceAccount, **kwargs: Any) -> SourceDrive:
    fields = {
        "external_id": "ext-1",
        "name": "Main",
        "short_name": "main",
        "rules": [],
    }
    fields.update(kwargs)
    return services.create_drive(account, **fields)


def backend(external_id: str = "ext-1") -> DummyBackend:
    return ApiDummyAdapter.backends.setdefault(external_id, DummyBackend())


# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------


ADMIN_ONLY = [
    ("post", "/accounts/"),
    ("post", "/accounts/connect/"),
    ("get", "/adapters/"),
    ("post", "/drives/"),
    ("post", "/drives/preview/"),
    ("get", "/drives/default-rules/"),
    ("get", "/rules/"),
    ("post", "/rules/test/"),
    ("get", "/ignored/"),
    ("get", "/oauth/callback/"),
]


class TestPermissions:
    @pytest.mark.parametrize(
        ("method", "url"),
        [*ADMIN_ONLY, ("get", "/accounts/"), ("get", "/drives/")],
    )
    def test_anonymous_rejected(
        self,
        rest_api_client: APIClient,
        method: str,
        url: str,
    ) -> None:
        response = getattr(rest_api_client, method)(API + url)
        assert response.status_code in {401, 403}

    @pytest.mark.parametrize(("method", "url"), ADMIN_ONLY)
    def test_regular_user_rejected(
        self,
        user_client: APIClient,
        method: str,
        url: str,
    ) -> None:
        response = getattr(user_client, method)(API + url, {}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.parametrize("url", ["/accounts/", "/drives/"])
    def test_regular_user_sees_no_sources_of_others(
        self,
        user_client: APIClient,
        account: SourceAccount,
        url: str,
    ) -> None:
        make_drive(account)
        assert user_client.get(API + url).json() == []

    def test_staff_user_allowed(
        self,
        rest_api_client: APIClient,
    ) -> None:
        staff = UserFactory(username="staff", is_staff=True)
        rest_api_client.force_authenticate(staff)
        assert rest_api_client.get(f"{API}/accounts/").status_code == 200

    def test_status_readable_by_regular_user(self, user_client: APIClient) -> None:
        assert user_client.get(f"{API}/status/").status_code == 200


# --------------------------------------------------------------------------
# Status and adapters
# --------------------------------------------------------------------------


class TestStatus:
    def test_keeps_enabled_flag_and_lists_drives(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        settings: Settings,
    ) -> None:
        settings.SOURCES_ENABLED = False
        drive = make_drive(account)
        response = admin_client.get(f"{API}/status/")
        data = response.json()
        assert data["enabled"] is False
        assert len(data["drives"]) == 1
        entry = data["drives"][0]
        assert entry["id"] == drive.pk
        assert entry["account_name"] == "Dummy"
        assert entry["adapter_type"] == "dummy-api"
        assert entry["health"] == "never"
        assert entry["sync_state"]["items_total"] == 0

    @pytest.mark.parametrize(
        ("setup", "expected"),
        [
            ({}, "ok"),
            ({"last_error": "boom"}, "error"),
            ({"active": False}, "inactive"),
            ({"account_status": "reauth_required"}, "reauth_required"),
            ({"account_status": "error"}, "error"),
        ],
    )
    def test_health(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        setup: dict[str, Any],
        expected: str,
    ) -> None:
        from django.utils import timezone

        drive = make_drive(account, active=setup.get("active", True))
        drive.sync_state.last_run = timezone.now()
        drive.sync_state.last_error = setup.get("last_error", "")
        drive.sync_state.save()
        if "account_status" in setup:
            account.status = setup["account_status"]
            account.save()
        data = admin_client.get(f"{API}/status/").json()
        assert data["drives"][0]["health"] == expected

    def test_drive_without_sync_state(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        SourceDriveFactory(account=account)
        data = admin_client.get(f"{API}/status/").json()
        assert data["drives"][0]["sync_state"] is None
        assert data["drives"][0]["health"] == "never"


class TestAdapters:
    def test_lists_registered_adapters_with_capabilities(
        self,
        admin_client: APIClient,
    ) -> None:
        data = admin_client.get(f"{API}/adapters/").json()
        by_key = {a["type_key"]: a for a in data}
        assert "local" in by_key
        assert by_key["local"]["capabilities"]["preview"] is True
        assert by_key["dummy-oauth"]["capabilities"]["interactive_auth"] is True
        assert by_key["dummy-oauth"]["display_name"] == "Dummy OAuth"


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------


class TestAccounts:
    def test_create_local_account(self, admin_client: APIClient, admin_user) -> None:
        response = admin_client.post(
            f"{API}/accounts/",
            {"adapter_type": "local", "name": "Server"},
            format="json",
        )
        assert response.status_code == 201, response.json()
        account = SourceAccount.objects.get(pk=response.json()["id"])
        assert account.owner == admin_user
        assert response.json()["adapter_name"] == "Local folder"

    def test_credentials_never_exposed(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        account.credentials = {"refresh_token": "very-secret"}
        account.save()
        response = admin_client.get(f"{API}/accounts/{account.pk}/")
        body = response.content.decode()
        assert "very-secret" not in body
        assert "credentials" not in response.json()
        assert response.json()["has_credentials"] is True

    def test_unknown_adapter_rejected(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            f"{API}/accounts/",
            {"adapter_type": "nope", "name": "x"},
            format="json",
        )
        assert response.status_code == 400
        assert "adapter_type" in response.json()

    def test_sign_in_adapter_must_use_connect(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            f"{API}/accounts/",
            {"adapter_type": "dummy-oauth", "name": "x"},
            format="json",
        )
        assert response.status_code == 400

    def test_rename_but_not_change_type(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        response = admin_client.patch(
            f"{API}/accounts/{account.pk}/",
            {"name": "Renamed"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["name"] == "Renamed"
        response = admin_client.patch(
            f"{API}/accounts/{account.pk}/",
            {"adapter_type": "local"},
            format="json",
        )
        assert response.status_code == 400

    def test_status_fields_read_only(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        admin_client.patch(
            f"{API}/accounts/{account.pk}/",
            {"status": "error", "username": "evil"},
            format="json",
        )
        account.refresh_from_db()
        assert account.status == SourceAccount.Status.OK
        assert account.username == ""

    def test_delete_account_keeps_files(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        b = backend()
        b.create("/a.pdf", b"a")
        before = b.snapshot()
        response = admin_client.delete(f"{API}/accounts/{account.pk}/")
        assert response.status_code == 204
        assert not SourceDrive.objects.filter(pk=drive.pk).exists()
        assert b.snapshot() == before

    def test_drive_count(self, admin_client: APIClient, account: SourceAccount) -> None:
        make_drive(account)
        data = admin_client.get(f"{API}/accounts/").json()
        assert data[0]["drive_count"] == 1


class TestConnect:
    def _connect(self, client: APIClient, **extra: Any) -> str:
        response = client.post(
            f"{API}/accounts/connect/",
            {"adapter_type": "dummy-oauth", "kind": "business", **extra},
            format="json",
        )
        assert response.status_code == 200, response.json()
        url = response.json()["authorize_url"]
        return parse_qs(urlparse(url).query)["state"][0]

    def test_full_flow_creates_account(
        self,
        admin_client: APIClient,
        admin_user,
    ) -> None:
        state = self._connect(admin_client)
        start = OAuthDummyAdapter.calls[0][1]
        assert start["redirect_uri"].endswith("/api/sources/oauth/callback/")
        assert start["kind"] == "business"
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"code": "abc", "state": state},
        )
        assert response.status_code == 302
        account = SourceAccount.objects.get(adapter_type="dummy-oauth")
        assert response["Location"] == f"/sources?connected={account.pk}"
        assert account.credentials == {"refresh_token": "rt-abc"}
        assert account.kind == "business"
        assert account.owner == admin_user
        finish = OAuthDummyAdapter.calls[1][1]
        assert finish["session"]["verifier"] == "v-123"
        assert finish["params"]["code"] == "abc"

    def test_redirect_uri_uses_paperless_url(
        self,
        admin_client: APIClient,
        settings: Settings,
    ) -> None:
        settings.PAPERLESS_URL = "https://paperless.example.test"
        self._connect(admin_client)
        assert (
            OAuthDummyAdapter.calls[0][1]["redirect_uri"]
            == "https://paperless.example.test/api/sources/oauth/callback/"
        )

    def test_state_is_single_use(self, admin_client: APIClient) -> None:
        state = self._connect(admin_client)
        admin_client.get(f"{API}/oauth/callback/", {"code": "a", "state": state})
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"code": "b", "state": state},
        )
        assert "connect_error=" in response["Location"]
        assert SourceAccount.objects.filter(adapter_type="dummy-oauth").count() == 1

    def test_unknown_state_rejected(self, admin_client: APIClient) -> None:
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"code": "a", "state": "forged"},
        )
        assert response.status_code == 302
        assert "connect_error=" in response["Location"]
        assert not OAuthDummyAdapter.calls

    def test_state_bound_to_user(
        self,
        admin_client: APIClient,
    ) -> None:
        state = self._connect(admin_client)
        other = UserFactory(username="other-admin", is_staff=True)
        admin_client.force_authenticate(other)
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"code": "a", "state": state},
        )
        assert "connect_error=" in response["Location"]
        assert not SourceAccount.objects.filter(adapter_type="dummy-oauth").exists()

    def test_expired_state_rejected(self, admin_client: APIClient) -> None:
        state = self._connect(admin_client)
        with mock.patch("sources.views.OAUTH_STATE_TTL", -1):
            response = admin_client.get(
                f"{API}/oauth/callback/",
                {"code": "a", "state": state},
            )
        assert "connect_error=" in response["Location"]

    def test_provider_error_is_shown(self, admin_client: APIClient) -> None:
        state = self._connect(admin_client)
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"state": state, "error": "access_denied", "error_description": "No"},
        )
        assert response["Location"] == "/sources?connect_error=No"

    def test_finish_error_is_shown(self, admin_client: APIClient) -> None:
        OAuthDummyAdapter.finish_error = ValueError("Token exchange failed")
        state = self._connect(admin_client)
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"code": "a", "state": state},
        )
        assert "Token+exchange+failed" in response["Location"]
        assert not SourceAccount.objects.filter(adapter_type="dummy-oauth").exists()

    def test_same_account_is_reauthenticated_not_duplicated(
        self,
        admin_client: APIClient,
    ) -> None:
        existing = SourceAccountFactory(
            adapter_type="dummy-oauth",
            tenant_id="tenant-1",
            username="markus@example.test",
            name="My name",
            status=SourceAccount.Status.REAUTH_REQUIRED,
            status_message="expired",
        )
        state = self._connect(admin_client)
        admin_client.get(f"{API}/oauth/callback/", {"code": "new", "state": state})
        existing.refresh_from_db()
        assert SourceAccount.objects.filter(adapter_type="dummy-oauth").count() == 1
        assert existing.status == SourceAccount.Status.OK
        assert existing.status_message == ""
        assert existing.credentials == {"refresh_token": "rt-new"}
        assert existing.name == "My name"

    def test_reauth_of_given_account(self, admin_client: APIClient) -> None:
        existing = SourceAccountFactory(adapter_type="dummy-oauth", kind="business")
        state = self._connect(admin_client, account=existing.pk, kind=None)
        admin_client.get(f"{API}/oauth/callback/", {"code": "x", "state": state})
        existing.refresh_from_db()
        assert existing.credentials == {"refresh_token": "rt-x"}
        assert OAuthDummyAdapter.calls[0][1]["kind"] == "business"

    def test_connect_rejects_adapter_without_sign_in(
        self,
        admin_client: APIClient,
    ) -> None:
        response = admin_client.post(
            f"{API}/accounts/connect/",
            {"adapter_type": "local"},
            format="json",
        )
        assert response.status_code == 400

    def test_connect_rejects_account_of_other_type(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        response = admin_client.post(
            f"{API}/accounts/connect/",
            {"adapter_type": "dummy-oauth", "account": account.pk},
            format="json",
        )
        assert response.status_code == 400

    def test_admin_consent(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            f"{API}/accounts/admin-consent/",
            {"adapter_type": "dummy-oauth", "tenant": "contoso"},
            format="json",
        )
        assert response.status_code == 200
        url = response.json()["authorize_url"]
        assert url.startswith("https://login.test/contoso/adminconsent")
        state = parse_qs(urlparse(url).query)["state"][0]
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"state": state, "admin_consent": "True", "tenant": "contoso"},
        )
        assert response["Location"] == "/sources?admin_consent=ok"
        # finish_auth not called
        assert OAuthDummyAdapter.calls == [("consent", {"write": False})]

    def test_admin_consent_error(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            f"{API}/accounts/admin-consent/",
            {"adapter_type": "dummy-oauth", "tenant": "contoso"},
            format="json",
        )
        state = parse_qs(urlparse(response.json()["authorize_url"]).query)["state"][0]
        response = admin_client.get(
            f"{API}/oauth/callback/",
            {"state": state, "error": "consent_required"},
        )
        assert response["Location"] == "/sources?connect_error=consent_required"

    def test_admin_consent_rejects_adapter_without_sign_in(
        self,
        admin_client: APIClient,
    ) -> None:
        response = admin_client.post(
            f"{API}/accounts/admin-consent/",
            {"adapter_type": "local", "tenant": "x"},
            format="json",
        )
        assert response.status_code == 400


class TestDiscovery:
    @pytest.fixture
    def oauth_account(self) -> SourceAccount:
        return SourceAccountFactory(adapter_type="dummy-oauth")

    def test_available_drives(
        self,
        admin_client: APIClient,
        oauth_account: SourceAccount,
    ) -> None:
        url = f"{API}/accounts/{oauth_account.pk}/available-drives/"
        data = admin_client.get(url).json()
        assert [d["external_id"] for d in data] == ["b!personal", "b!lib"]
        assert data[1]["site_name"] == "Team site"
        data = admin_client.get(url, {"search": "doc"}).json()
        assert [d["name"] for d in data] == ["Documents"]

    def test_folders(
        self,
        admin_client: APIClient,
        oauth_account: SourceAccount,
    ) -> None:
        url = f"{API}/accounts/{oauth_account.pk}/folders/"
        data = admin_client.get(url, {"drive": "b!lib", "path": "/Finance"}).json()
        assert data == [
            {"name": "Scans", "path": "/Finance/Scans"},
            {"name": "Tax", "path": "/Finance/Tax"},
        ]
        assert admin_client.get(url).status_code == 400
        response = admin_client.get(url, {"drive": "b!lib", "path": "/bad"})
        assert response.status_code == 400

    def test_expired_sign_in_marks_account(
        self,
        admin_client: APIClient,
        oauth_account: SourceAccount,
    ) -> None:
        OAuthDummyAdapter.discovery_error = AuthExpired("token revoked")
        response = admin_client.get(
            f"{API}/accounts/{oauth_account.pk}/available-drives/",
        )
        assert response.status_code == 409
        assert response.json()["code"] == "reauth_required"
        oauth_account.refresh_from_db()
        assert oauth_account.status == SourceAccount.Status.REAUTH_REQUIRED
        assert oauth_account.status_message == "token revoked"

    def test_unavailable_is_503(
        self,
        admin_client: APIClient,
        oauth_account: SourceAccount,
    ) -> None:
        OAuthDummyAdapter.discovery_error = SourceUnavailable("Graph down")
        response = admin_client.get(
            f"{API}/accounts/{oauth_account.pk}/folders/",
            {"drive": "x"},
        )
        assert response.status_code == 503
        assert response.json()["code"] == "source_unavailable"
        assert "Graph down" not in response.json()["detail"]

    def test_not_supported(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        response = admin_client.get(f"{API}/accounts/{account.pk}/available-drives/")
        assert response.status_code == 400
        assert response.json()["code"] == "connect_not_supported"


# --------------------------------------------------------------------------
# Drives
# --------------------------------------------------------------------------


class TestDrives:
    def test_create_with_default_rules_and_initial_sync(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.post(
                f"{API}/drives/",
                {
                    "account": account.pk,
                    "external_id": "ext-1",
                    "name": "Business Docs",
                    "kind": "onedrive",
                },
                format="json",
            )
        assert response.status_code == 201, response.json()
        data = response.json()
        drive = SourceDrive.objects.get(pk=data["id"])
        assert drive.short_name == "business-docs"
        assert drive.root_path == "/"
        assert hasattr(drive, "sync_state")
        assert drive.path_rules.count() == len(services.DEFAULT_PATH_RULES)
        assert data["rule_count"] == len(services.DEFAULT_PATH_RULES)
        assert data["sync_task_id"]
        queued.assert_called_once()
        assert queued.call_args.kwargs["args"] == (drive.pk,)
        assert queued.call_args.kwargs["task_id"] == data["sync_task_id"]

    def test_create_with_rules(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
    ) -> None:
        response = admin_client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": "ext-1",
                "root_path": "Finance\\2024/",
                "name": "Finance",
                "short_name": "fin",
                "rules": [
                    {"kind": "include", "expression": "*.pdf"},
                    {"kind": "exclude", "expression": "dummy://root/Finance/Old/"},
                ],
            },
            format="json",
        )
        assert response.status_code == 201, response.json()
        drive = SourceDrive.objects.get(pk=response.json()["id"])
        assert drive.root_path == "/Finance/2024"
        assert drive.short_name == "fin"
        rules = list(drive.path_rules.values_list("kind", "expression", "original"))
        assert rules == [
            ("include", "*.pdf", "*.pdf"),
            ("exclude", "/Finance/Old/", "dummy://root/Finance/Old/"),
        ]

    def test_create_with_empty_rules_includes_everything(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
    ) -> None:
        response = admin_client.post(
            f"{API}/drives/",
            {"account": account.pk, "external_id": "e", "name": "X", "rules": []},
            format="json",
        )
        assert response.status_code == 201
        assert PathRule.objects.count() == 0

    def test_invalid_rules_rejected_per_rule(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        response = admin_client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": "ext-1",
                "name": "X",
                "rules": [
                    {"kind": "include", "expression": "*.pdf"},
                    {"kind": "exclude", "expression": "/a/../b"},
                    {"kind": "exclude", "expression": "[abc"},
                ],
            },
            format="json",
        )
        assert response.status_code == 400
        errors = response.json()["rules"]
        assert errors[0] == {}
        assert "expression" in errors[1]
        assert "expression" in errors[2]
        assert not SourceDrive.objects.exists()

    def test_duplicate_folder_rejected(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        make_drive(account, root_path="/A")
        response = admin_client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": "ext-1",
                "root_path": "/A/",
                "name": "Y",
            },
            format="json",
        )
        assert response.status_code == 400

    def test_short_name_made_unique(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
    ) -> None:
        make_drive(account, short_name="docs")
        response = admin_client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": "ext-2",
                "name": "Docs",
                "rules": [],
            },
            format="json",
        )
        assert response.json()["short_name"] == "docs-2"

    def test_root_path_outside_rejected(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        response = admin_client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": "e",
                "root_path": "/../x",
                "name": "Y",
            },
            format="json",
        )
        assert response.status_code == 400
        assert "root_path" in response.json()

    def test_account_without_adapter_rejected(self, admin_client: APIClient) -> None:
        orphan = SourceAccountFactory(adapter_type="not-installed")
        response = admin_client.post(
            f"{API}/drives/",
            {"account": orphan.pk, "external_id": "e", "name": "Y"},
            format="json",
        )
        assert response.status_code == 400

    def test_update_settings(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"name": "New", "priority": 5, "active": False, "case_sensitive": True},
            format="json",
        )
        assert response.status_code == 200
        drive.refresh_from_db()
        assert (drive.name, drive.priority, drive.active, drive.case_sensitive) == (
            "New",
            5,
            False,
            True,
        )

    def test_rename_trims_name(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"name": "  Invoices  "},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["name"] == "Invoices"
        drive.refresh_from_db()
        assert drive.name == "Invoices"
        # the short name, used in /<short name>/<path>, does not follow
        assert drive.short_name == "main"

    @pytest.mark.parametrize("name", ["Other", "other", " OTHER "])
    def test_rename_to_taken_name_is_refused(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        name: str,
    ) -> None:
        drive = make_drive(account)
        make_drive(account, external_id="ext-2", name="Other", short_name="other")
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"name": name},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["name"][0] == "A source with this name already exists."
        drive.refresh_from_db()
        assert drive.name == "Main"

    def test_rename_to_own_name_in_other_case(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"name": "MAIN"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["name"] == "MAIN"

    @pytest.mark.parametrize("name", ["", "   "])
    def test_blank_name_is_refused(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        name: str,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"name": name},
            format="json",
        )
        assert response.status_code == 400
        assert "name" in response.json()

    def test_create_with_taken_name_is_refused(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        make_drive(account)
        response = admin_client.post(
            f"{API}/drives/",
            {"account": account.pk, "external_id": "ext-2", "name": "main "},
            format="json",
        )
        assert response.status_code == 400
        assert "name" in response.json()

    def test_short_name_cannot_change(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"short_name": "renamed"},
            format="json",
        )
        assert response.status_code == 400
        assert "short_name" in response.json()
        # sending the unchanged value (full PUT-like payloads) is fine
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"short_name": "main", "name": "Main"},
            format="json",
        )
        assert response.status_code == 200

    def test_create_with_taken_short_name_is_refused(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        make_drive(account)
        response = admin_client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": "ext-2",
                "name": "Second",
                "short_name": "main",
            },
            format="json",
        )
        assert response.status_code == 400
        assert "short_name" in response.json()

    def test_rename_shows_in_locations_and_filter_options(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        location = DocumentLocationFactory(drive=drive)
        admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"name": "Renamed"},
            format="json",
        )
        options = admin_client.get(f"{API}/filter-options/").json()
        assert [d["name"] for d in options] == ["Renamed"]
        data = admin_client.get(
            f"{API}/documents/{location.document_id}/",
        ).json()
        assert data["locations"][0]["drive_name"] == "Renamed"
        assert data["locations"][0]["drive_short_name"] == "main"

    def test_photo_heuristic_is_off_by_default_and_can_be_enabled(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        data = admin_client.get(f"{API}/drives/{drive.pk}/").json()
        assert data["photo_heuristic"] is False
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"photo_heuristic": True},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["photo_heuristic"] is True
        drive.refresh_from_db()
        assert drive.photo_heuristic is True

    @pytest.mark.parametrize(
        "change",
        [{"external_id": "other"}, {"root_path": "/Other"}, {"rules": []}],
    )
    def test_identity_cannot_change(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        change: dict[str, Any],
    ) -> None:
        drive = make_drive(account)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            change,
            format="json",
        )
        assert response.status_code == 400

    def test_account_cannot_change(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        other = SourceAccountFactory(adapter_type=ApiDummyAdapter.type_key)
        response = admin_client.patch(
            f"{API}/drives/{drive.pk}/",
            {"account": other.pk},
            format="json",
        )
        assert response.status_code == 400

    def test_filter_by_account_and_counts(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        make_drive(
            SourceAccountFactory(adapter_type="dummy-api"),
            external_id="o",
            short_name="o",
        )
        DocumentLocationFactory(drive=drive)
        IgnoredItemFactory(drive=drive)
        PathRuleFactory(drive=drive)
        data = admin_client.get(f"{API}/drives/", {"account": account.pk}).json()
        assert [d["id"] for d in data] == [drive.pk]
        assert data[0]["document_count"] == 1
        assert data[0]["ignored_count"] == 1
        assert data[0]["rule_count"] == 1
        assert "rules" not in data[0]

    def test_delete_keeps_files_and_documents(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        b = backend()
        b.create("/a.pdf", b"a")
        location = DocumentLocationFactory(drive=drive)
        before = b.snapshot()
        assert admin_client.delete(f"{API}/drives/{drive.pk}/").status_code == 204
        assert b.snapshot() == before
        assert Document.objects.filter(pk=location.document_id).exists()


class TestSyncAction:
    def test_queues_sync(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive = make_drive(account)
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.post(f"{API}/drives/{drive.pk}/sync/")
        assert response.status_code == 202
        assert response.json()["task_id"]
        queued.assert_called_once()
        assert queued.call_args.kwargs["args"] == (drive.pk,)

    def test_disabled(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        settings: Settings,
        queued: mock.MagicMock,
    ) -> None:
        settings.SOURCES_ENABLED = False
        drive = make_drive(account)
        response = admin_client.post(f"{API}/drives/{drive.pk}/sync/")
        assert response.status_code == 409
        assert response.json()["code"] == "disabled"
        queued.assert_not_called()

    def test_inactive(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
    ) -> None:
        drive = make_drive(account, active=False)
        response = admin_client.post(f"{API}/drives/{drive.pk}/sync/")
        assert response.status_code == 409
        assert response.json()["code"] == "inactive"


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


class TestDriveRules:
    def test_get_and_replace(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive = make_drive(account, rules=[{"kind": "include", "expression": "*.pdf"}])
        url = f"{API}/drives/{drive.pk}/rules/"
        data = admin_client.get(url).json()
        assert [(r["kind"], r["expression"]) for r in data] == [("include", "*.pdf")]
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.put(
                url,
                {
                    "rules": [
                        {"kind": "exclude", "expression": "Photos/", "comment": "pics"},
                        {"kind": "include", "expression": "/Scans/**"},
                    ],
                },
                format="json",
            )
        assert response.status_code == 200
        assert [
            (r["kind"], r["expression"], r["position"]) for r in response.json()
        ] == [
            ("exclude", "Photos/", 0),
            ("include", "/Scans/**", 1),
        ]
        queued.assert_called_once()

    def test_replace_invalid_keeps_old_rules(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
    ) -> None:
        drive = make_drive(account, rules=[{"kind": "include", "expression": "*.pdf"}])
        response = admin_client.put(
            f"{API}/drives/{drive.pk}/rules/",
            {"rules": [{"kind": "include", "expression": "{a,b"}]},
            format="json",
        )
        assert response.status_code == 400
        assert "expression" in response.json()["rules"][0]
        assert list(drive.path_rules.values_list("expression", flat=True)) == ["*.pdf"]
        queued.assert_not_called()

    def test_replace_with_unknown_kind(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.put(
            f"{API}/drives/{drive.pk}/rules/",
            {"rules": [{"kind": "maybe", "expression": "*"}]},
            format="json",
        )
        assert response.status_code == 400


class TestRuleCrud:
    def test_create_normalizes_and_triggers_sync(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive = make_drive(account)
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.post(
                f"{API}/rules/",
                {
                    "drive": drive.pk,
                    "kind": "exclude",
                    "expression": "dummy://root/A//B/",
                },
                format="json",
            )
        assert response.status_code == 201, response.json()
        assert response.json()["expression"] == "dummy://root/A//B/"
        assert response.json()["normalized"] == "/A/B/"
        queued.assert_called_once()

    def test_create_invalid(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        response = admin_client.post(
            f"{API}/rules/",
            {"drive": drive.pk, "kind": "exclude", "expression": "../x"},
            format="json",
        )
        assert response.status_code == 400
        assert "expression" in response.json()

    def test_update_and_delete(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive = make_drive(account, rules=[{"kind": "include", "expression": "*.pdf"}])
        rule = drive.path_rules.get()
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.patch(
                f"{API}/rules/{rule.pk}/",
                {"expression": "./Docs\\*.pdf"},
                format="json",
            )
        assert response.status_code == 200, response.json()
        rule.refresh_from_db()
        assert rule.original == "./Docs\\*.pdf"
        assert rule.expression == "Docs/*.pdf"
        with django_capture_on_commit_callbacks(execute=True):
            assert admin_client.delete(f"{API}/rules/{rule.pk}/").status_code == 204
        assert queued.call_count == 2

    def test_cannot_move_rule_to_other_drive(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account, rules=[{"kind": "include", "expression": "*.pdf"}])
        other = make_drive(account, external_id="ext-2", short_name="other")
        rule = drive.path_rules.get()
        response = admin_client.patch(
            f"{API}/rules/{rule.pk}/",
            {"drive": other.pk},
            format="json",
        )
        assert response.status_code == 400

    def test_filter_by_drive(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account, rules=[{"kind": "include", "expression": "*.pdf"}])
        make_drive(
            account,
            external_id="x",
            short_name="x",
            rules=[{"kind": "include", "expression": "*.txt"}],
        )
        data = admin_client.get(f"{API}/rules/", {"drive": drive.pk}).json()
        assert [r["expression"] for r in data] == ["*.pdf"]
        assert len(admin_client.get(f"{API}/rules/").json()) == 2


class TestRuleTest:
    def test_stored_rules(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(
            account,
            rules=[
                {"kind": "include", "expression": "*.{pdf,jpg}"},
                {"kind": "exclude", "expression": "Pictures/"},
            ],
        )
        url = f"{API}/rules/test/"
        data = admin_client.post(
            url,
            {"drive": drive.pk, "path": "/Pictures/IMG_1234.jpg"},
            format="json",
        ).json()
        assert data == {
            "path": "/Pictures/IMG_1234.jpg",
            "included": False,
            "rule": 1,
            "kind": "exclude",
            "expression": "Pictures/",
        }
        data = admin_client.post(
            url,
            {"drive": drive.pk, "path": "Scans\\a.PDF"},
            format="json",
        ).json()
        assert data["included"] is True
        assert data["rule"] == 0
        assert data["path"] == "/Scans/a.PDF"
        data = admin_client.post(
            url,
            {"drive": drive.pk, "path": "/notes.txt"},
            format="json",
        ).json()
        assert data["included"] is False
        assert data["rule"] is None

    def test_native_path(self, admin_client: APIClient, account: SourceAccount) -> None:
        drive = make_drive(account, rules=[{"kind": "exclude", "expression": "/A/"}])
        data = admin_client.post(
            f"{API}/rules/test/",
            {"drive": drive.pk, "path": "dummy://root/A/x.pdf"},
            format="json",
        ).json()
        assert data["path"] == "/A/x.pdf"
        assert data["included"] is False

    def test_unsaved_rules_for_unsaved_drive(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        data = admin_client.post(
            f"{API}/rules/test/",
            {
                "account": account.pk,
                "external_id": "new",
                "path": "/a/b.PDF",
                "case_sensitive": True,
                "rules": [{"kind": "include", "expression": "*.pdf"}],
            },
            format="json",
        ).json()
        assert data["included"] is False  # case-sensitive

    def test_errors(self, admin_client: APIClient, account: SourceAccount) -> None:
        url = f"{API}/rules/test/"
        assert admin_client.post(url, {"path": "/a"}, format="json").status_code == 400
        response = admin_client.post(
            url,
            {"account": account.pk, "external_id": "x", "path": "/a"},
            format="json",
        )
        assert response.status_code == 400
        assert "rules" in response.json()
        drive = make_drive(account)
        response = admin_client.post(
            url,
            {"drive": drive.pk, "path": "/../etc/passwd"},
            format="json",
        )
        assert response.status_code == 400
        assert "path" in response.json()
        response = admin_client.post(
            url,
            {
                "drive": drive.pk,
                "path": "/a",
                "rules": [{"kind": "include", "expression": "[x"}],
            },
            format="json",
        )
        assert response.status_code == 400
        assert "expression" in response.json()["rules"][0]


class TestPreview:
    def _files(self) -> DummyBackend:
        b = backend()
        for path in (
            "/Scans/a.pdf",
            "/Scans/b.jpg",
            "/Pictures/IMG_1.jpg",
            "/Pictures/IMG_2.jpg",
            "/Videos/v.mp4",
            "/notes.txt",
        ):
            b.create(path, path.encode())
        return b

    def test_stored_rules(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(
            account,
            rules=[
                {"kind": "include", "expression": "*.{pdf,jpg}"},
                {"kind": "exclude", "expression": "Pictures/"},
            ],
        )
        b = self._files()
        before = b.snapshot()
        response = admin_client.post(
            f"{API}/drives/{drive.pk}/rules/preview/",
            {},
            format="json",
        )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["total"] == 6
        assert data["included"] == 2
        assert data["excluded"] == 4
        assert data["not_included"] == 2
        assert sorted(data["included_samples"]) == ["/Scans/a.pdf", "/Scans/b.jpg"]
        assert data["rule_counts"] == [2, 2]
        assert {"path": "/Pictures/IMG_1.jpg", "rule": 1} in data["excluded_samples"]
        assert {"path": "/notes.txt", "rule": None} in data["excluded_samples"]
        assert data["truncated"] is False
        assert b.snapshot() == before
        drive.sync_state.refresh_from_db()
        assert drive.sync_state.cursor is None

    def test_unsaved_rules_on_saved_drive(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account, rules=[{"kind": "include", "expression": "*.pdf"}])
        self._files()
        data = admin_client.post(
            f"{API}/drives/{drive.pk}/rules/preview/",
            {"rules": [], "limit": 4},
            format="json",
        ).json()
        assert data["total"] == 4
        assert data["included"] == 4
        assert data["truncated"] is True
        assert data["limit"] == 4
        # stored rules untouched
        assert list(drive.path_rules.values_list("expression", flat=True)) == ["*.pdf"]

    def test_unsaved_drive_with_default_rules(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        self._files()
        response = admin_client.post(
            f"{API}/drives/preview/",
            {"account": account.pk, "external_id": "ext-1"},
            format="json",
        )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert sorted(data["included_samples"]) == [
            "/Scans/a.pdf",
            "/Scans/b.jpg",
            "/notes.txt",
        ]
        assert len(data["rule_counts"]) == len(services.DEFAULT_PATH_RULES)
        assert not SourceDrive.objects.exists()

    def test_unsaved_drive_invalid_rules(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        response = admin_client.post(
            f"{API}/drives/preview/",
            {
                "account": account.pk,
                "external_id": "ext-1",
                "rules": [
                    {"kind": "include", "expression": "*.pdf"},
                    {"kind": "include", "expression": "a/../../b"},
                ],
            },
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["rules"][0] == {}
        assert "expression" in response.json()["rules"][1]

    def test_not_supported(self, admin_client: APIClient) -> None:
        account = SourceAccountFactory(adapter_type=NoPreviewAdapter.type_key)
        response = admin_client.post(
            f"{API}/drives/preview/",
            {"account": account.pk, "external_id": "x", "rules": []},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "preview_not_supported"

    def test_source_unavailable(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        ApiDummyAdapter.fail = SourceUnavailable("offline")
        response = admin_client.post(
            f"{API}/drives/preview/",
            {"account": account.pk, "external_id": "x", "rules": []},
            format="json",
        )
        assert response.status_code == 503

    def test_throttled_returns_code_and_retry_after(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        ApiDummyAdapter.fail = Throttled(41.2, "Graph says slow down")
        response = admin_client.post(
            f"{API}/drives/preview/",
            {"account": account.pk, "external_id": "x", "rules": []},
            format="json",
        )
        assert response.status_code == 503
        body = response.json()
        assert body["code"] == "throttled"
        assert int(body["retry_after"]) == 42
        assert "Graph" not in body["detail"]

    def test_saved_drive_preview_reports_partial(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        known = KnownPaths(paths=iter(["/Scans/a.pdf"]), complete=False)
        with mock.patch.object(ApiDummyAdapter, "known_paths", return_value=known):
            data = admin_client.post(
                f"{API}/drives/{drive.pk}/rules/preview/",
                {},
                format="json",
            ).json()
        assert data["partial"] is True
        assert data["total"] == 1

    def test_auth_expired_marks_account(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        ApiDummyAdapter.fail = AuthExpired("expired")
        response = admin_client.post(
            f"{API}/drives/{drive.pk}/rules/preview/",
            {},
            format="json",
        )
        assert response.status_code == 409
        account.refresh_from_db()
        assert account.status == SourceAccount.Status.REAUTH_REQUIRED

    def test_local_folder_end_to_end(
        self,
        admin_client: APIClient,
        tmp_path,
    ) -> None:
        root = tmp_path / "docs"
        (root / "Scans").mkdir(parents=True)
        (root / "Pictures").mkdir()
        (root / "Scans" / "a.pdf").write_bytes(b"a")
        (root / "Pictures" / "p.jpg").write_bytes(b"p")
        (root / ".hidden.pdf").write_bytes(b"h")
        account = admin_client.post(
            f"{API}/accounts/",
            {"adapter_type": "local", "name": "Server"},
            format="json",
        ).json()
        data = admin_client.post(
            f"{API}/drives/preview/",
            {
                "account": account["id"],
                "external_id": str(root),
                "rules": [
                    {"kind": "include", "expression": "*.{pdf,jpg}"},
                    {"kind": "exclude", "expression": f"{root}/Pictures/"},
                    {"kind": "exclude", "expression": "**/.*"},
                ],
            },
            format="json",
        ).json()
        assert data["included_samples"] == ["/Scans/a.pdf"]
        assert data["rule_counts"] == [1, 1, 1]
        # nothing written next to the files or into the state directory
        assert sorted(p.name for p in root.rglob("*")) == [
            ".hidden.pdf",
            "Pictures",
            "Scans",
            "a.pdf",
            "p.jpg",
        ]
        from sources import conf

        assert not (conf.state_dir() / "local").exists()

    def test_default_rules_endpoint(self, admin_client: APIClient) -> None:
        data = admin_client.get(f"{API}/drives/default-rules/").json()
        assert len(data) == len(services.DEFAULT_PATH_RULES)
        assert data[0] == {"kind": "include", "expression": "*.pdf", "comment": "PDF"}


# --------------------------------------------------------------------------
# Ignored files
# --------------------------------------------------------------------------


class TestIgnored:
    def test_list_filter_and_paginate(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        IgnoredItemFactory(drive=drive, path="/b.jpg", reason="manual")
        IgnoredItemFactory(drive=drive, path="/a.jpg", reason="heuristic")
        IgnoredItemFactory()
        data = admin_client.get(f"{API}/ignored/", {"drive": drive.pk}).json()
        assert data["count"] == 2
        assert [i["path"] for i in data["results"]] == ["/a.jpg", "/b.jpg"]
        assert data["results"][0]["drive_name"] == "Main"
        data = admin_client.get(
            f"{API}/ignored/",
            {"drive": drive.pk, "reason": "manual"},
        ).json()
        assert [i["path"] for i in data["results"]] == ["/b.jpg"]

    def test_ignore_and_reinclude_trigger_sync(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive = make_drive(account)
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.post(
                f"{API}/ignored/",
                {"drive": drive.pk, "external_id": "id-9", "path": "Photos\\x.jpg"},
                format="json",
            )
        assert response.status_code == 201, response.json()
        item = IgnoredItem.objects.get()
        assert item.path == "/Photos/x.jpg"
        assert item.reason == IgnoredItem.Reason.MANUAL
        with django_capture_on_commit_callbacks(execute=True):
            assert admin_client.delete(f"{API}/ignored/{item.pk}/").status_code == 204
        assert not IgnoredItem.objects.exists()
        assert queued.call_count == 2

    def test_reinclude_heuristic_item_exempts_it(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        drive = make_drive(account)
        item = IgnoredItemFactory(drive=drive, external_id="id-7", reason="heuristic")
        with django_capture_on_commit_callbacks(execute=True):
            assert admin_client.delete(f"{API}/ignored/{item.pk}/").status_code == 204
        assert not IgnoredItem.objects.exists()
        assert list(
            PhotoCheckExemption.objects.values_list("drive_id", "external_id"),
        ) == [(drive.pk, "id-7")]
        assert queued.call_count == 1

    @pytest.mark.parametrize(("path", "exempt"), [("/a.pdf", False), ("/a.JPG", True)])
    def test_reinclude_manual_item_exempts_only_images(
        self,
        admin_client: APIClient,
        account: SourceAccount,
        queued: mock.MagicMock,
        path: str,
        exempt: bool,  # noqa: FBT001
    ) -> None:
        item = IgnoredItemFactory(
            drive=make_drive(account),
            reason="manual",
            path=path,
        )
        assert admin_client.delete(f"{API}/ignored/{item.pk}/").status_code == 204
        assert PhotoCheckExemption.objects.exists() is exempt

    def test_duplicate_rejected(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        drive = make_drive(account)
        IgnoredItemFactory(drive=drive, external_id="id-1")
        response = admin_client.post(
            f"{API}/ignored/",
            {"drive": drive.pk, "external_id": "id-1", "path": "/x"},
            format="json",
        )
        assert response.status_code == 400

    def test_no_update(self, admin_client: APIClient, account: SourceAccount) -> None:
        item = IgnoredItemFactory(drive=make_drive(account))
        response = admin_client.patch(
            f"{API}/ignored/{item.pk}/",
            {"path": "/y"},
            format="json",
        )
        assert response.status_code == 405


# --------------------------------------------------------------------------
# Document locations
# --------------------------------------------------------------------------


class TestDocumentLocations:
    def test_location_with_links(
        self,
        admin_client: APIClient,
        account: SourceAccount,
    ) -> None:
        main = make_drive(account, priority=10)
        document = DocumentFactory(filename=None)
        first = DocumentLocationFactory(
            document=document,
            drive=main,
            path="/Tax/x.pdf",
        )
        data = admin_client.get(f"{API}/documents/{document.pk}/").json()
        assert data["document"] == document.pk
        assert data["external"] is True
        assert data["indexed"] is True
        assert data["blocked_operations"] == sorted(BLOCKED_OPERATIONS)
        assert "edit_pdf" in data["blocked_operations"]
        assert "duplicate" not in data
        assert [loc["id"] for loc in data["locations"]] == [first.pk]
        assert data["locations"][0]["preferred"] is True
        assert data["locations"][0]["web_url"] == "https://example.test/open/Tax/x.pdf"
        assert data["locations"][0]["drive_short_name"] == "main"
        assert data["locations"][0]["file_name"] == "x.pdf"
        assert data["locations"][0]["external_id"] == first.external_id

    def test_document_without_locations(self, admin_client: APIClient) -> None:
        document = DocumentFactory()
        data = admin_client.get(f"{API}/documents/{document.pk}/").json()
        assert data == {
            "document": document.pk,
            "external": False,
            "indexed": False,
            "blocked_operations": [],
            "locations": [],
            "file_operation": None,
            "deleted_file": None,
            "on_delete": "keep",
        }

    def test_stored_original_with_location_is_not_indexed(
        self,
        admin_client: APIClient,
    ) -> None:
        """A document with its own stored file is never blocked (#51)."""
        location = DocumentLocationFactory(document__filename="0000001.pdf")
        data = admin_client.get(f"{API}/documents/{location.document_id}/").json()
        assert data["external"] is True
        assert data["indexed"] is False
        assert data["blocked_operations"] == []

    def test_missing_document(self, admin_client: APIClient) -> None:
        assert admin_client.get(f"{API}/documents/999999/").status_code == 404

    def test_web_url_none_for_unknown_adapter(self, admin_client: APIClient) -> None:
        location = DocumentLocationFactory(drive__account__adapter_type="not-installed")
        data = admin_client.get(f"{API}/documents/{location.document_id}/").json()
        assert data["locations"][0]["web_url"] is None

    def _grant_view(self, user: User) -> None:
        from django.contrib.auth.models import Permission

        user.user_permissions.add(Permission.objects.get(codename="view_document"))

    def test_owner_aware_permissions(
        self,
        rest_api_client: APIClient,
        account: SourceAccount,
    ) -> None:
        user = UserFactory(username="viewer")
        other = UserFactory(username="other")
        mine = DocumentFactory(owner=user)
        theirs = DocumentFactory(owner=other)
        unowned = DocumentFactory(owner=None)
        rest_api_client.force_authenticate(user)
        # without the global view permission
        assert rest_api_client.get(f"{API}/documents/{mine.pk}/").status_code == 403
        self._grant_view(user)
        user = type(user).objects.get(pk=user.pk)  # reset permission cache
        rest_api_client.force_authenticate(user)
        assert rest_api_client.get(f"{API}/documents/{mine.pk}/").status_code == 200
        assert rest_api_client.get(f"{API}/documents/{unowned.pk}/").status_code == 200
        assert rest_api_client.get(f"{API}/documents/{theirs.pk}/").status_code == 404

    def test_object_permission_grant(self, rest_api_client: APIClient) -> None:
        from guardian.shortcuts import assign_perm

        user = UserFactory(username="viewer")
        self._grant_view(user)
        document = DocumentFactory(owner=UserFactory(username="owner"))
        assign_perm("view_document", user, document)
        user = type(user).objects.get(pk=user.pk)
        rest_api_client.force_authenticate(user)
        assert rest_api_client.get(f"{API}/documents/{document.pk}/").status_code == 200


@pytest.mark.django_db
class TestIndexedDocuments:
    URL = f"{API}/documents/indexed/"

    def _indexed(self, **kwargs: Any) -> Document:
        location = DocumentLocationFactory(document__filename=None, **kwargs)
        return location.document

    def test_returns_indexed_subset(self, admin_client: APIClient) -> None:
        indexed = self._indexed()
        stored = DocumentLocationFactory(document__filename="0000001.pdf").document
        upstream = DocumentFactory()
        response = admin_client.post(
            self.URL,
            {"documents": [upstream.pk, indexed.pk, stored.pk, 999999]},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["indexed"] == [indexed.pk]
        assert data["blocked_operations"] == sorted(BLOCKED_OPERATIONS)

    def test_trashed_location_still_counts(self, admin_client: APIClient) -> None:
        """Same rule as the backend check: any location status."""
        document = self._indexed(status="deleted")
        data = admin_client.post(
            self.URL,
            {"documents": [document.pk]},
            format="json",
        ).json()
        assert data["indexed"] == [document.pk]

    def test_empty_and_invalid(self, admin_client: APIClient) -> None:
        response = admin_client.post(self.URL, {"documents": []}, format="json")
        assert response.json()["indexed"] == []
        assert admin_client.post(self.URL, {}, format="json").status_code == 400
        assert (
            admin_client.post(
                self.URL,
                {"documents": ["x"]},
                format="json",
            ).status_code
            == 400
        )

    def test_permissions(self, rest_api_client: APIClient) -> None:
        from django.contrib.auth.models import Permission

        user = UserFactory(username="viewer")
        mine = self._indexed()
        mine.owner = user
        mine.save()
        theirs = self._indexed()
        theirs.owner = UserFactory(username="other")
        theirs.save()
        rest_api_client.force_authenticate(user)
        body = {"documents": [mine.pk, theirs.pk]}
        assert rest_api_client.post(self.URL, body, format="json").status_code == 403
        user.user_permissions.add(Permission.objects.get(codename="view_document"))
        user = type(user).objects.get(pk=user.pk)
        rest_api_client.force_authenticate(user)
        data = rest_api_client.post(self.URL, body, format="json").json()
        assert data["indexed"] == [mine.pk]

    def test_unauthenticated(self, rest_api_client: APIClient) -> None:
        response = rest_api_client.post(self.URL, {"documents": [1]}, format="json")
        assert response.status_code in (401, 403)


# --------------------------------------------------------------------------
# OpenAPI: only new paths
# --------------------------------------------------------------------------


class TestOpenApi:
    def _schema(self, monkeypatch: pytest.MonkeyPatch, *, without_sources: bool):
        from drf_spectacular import plumbing
        from drf_spectacular.generators import SchemaGenerator
        from drf_spectacular.settings import spectacular_settings

        hooks = list(spectacular_settings.PREPROCESSING_HOOKS)
        if without_sources:
            hooks.append(drop_sources_endpoints)
        monkeypatch.setattr(spectacular_settings, "PREPROCESSING_HOOKS", hooks)
        plumbing._load_enum_name_overrides.cache_clear()
        return SchemaGenerator().get_schema(request=None, public=True)

    def test_sources_add_only_new_paths_and_components(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        full = self._schema(monkeypatch, without_sources=False)
        upstream = self._schema(monkeypatch, without_sources=True)
        new_paths = set(full["paths"]) - set(upstream["paths"])
        assert new_paths
        assert all(p.startswith("/api/sources/") for p in new_paths)
        for path, spec in upstream["paths"].items():
            assert full["paths"][path] == spec, path
        full_components = full["components"]["schemas"]
        for name, spec in upstream["components"]["schemas"].items():
            assert full_components.get(name) == spec, name

    def test_fork_enums_have_stable_names(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        schemas = self._schema(monkeypatch, without_sources=False)["components"][
            "schemas"
        ]
        for name in (
            "SourceAccountKindEnum",
            "SourceDriveKindEnum",
            "PathRuleKindEnum",
            "IgnoredItemReasonEnum",
            "DocumentLocationStatusEnum",
            "StorageRuleAssignmentEnum",
            "ReasonEnum",
        ):
            assert name in schemas, name


def drop_sources_endpoints(endpoints):
    """drf-spectacular preprocessing hook used by :class:`TestOpenApi`."""
    return [e for e in endpoints if not e[0].startswith("/api/sources/")]
