"""OAuth flow for personal and business Microsoft accounts (#25)."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import httpx
import pytest

from sources.exceptions import AuthExpired
from sources.exceptions import SourceUnavailable
from sources_onedrive import conf
from sources_onedrive import oauth
from sources_onedrive.tests.conftest import memory_account
from sources_onedrive.tests.fakes import MemoryAccount

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import GraphMock

REDIRECT = "https://paperless.example.com/api/sources/oauth/callback/"


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _sign_in(
    graph: GraphMock,
    account: FakeAccount,
    kind: str | None = None,
) -> oauth.AccountInfo:
    started = oauth.start(redirect_uri=REDIRECT, state="s1", kind=kind)
    code = graph.issue_auth_code(account)
    return oauth.finish(
        redirect_uri=REDIRECT,
        params={"code": code, "state": "s1"},
        session_data=started.session_data,
        transport=graph.transport(),
    )


class TestStart:
    def test_authorize_url_uses_pkce_and_scopes(self) -> None:
        started = oauth.start(redirect_uri=REDIRECT, state="abc")
        url = urlsplit(started.authorize_url)
        assert url.netloc == "login.microsoftonline.com"
        assert url.path == "/common/oauth2/v2.0/authorize"
        q = _query(started.authorize_url)
        assert q["client_id"] == "test-client-id"
        assert q["response_type"] == "code"
        assert q["redirect_uri"] == REDIRECT
        assert q["state"] == "abc"
        assert q["code_challenge_method"] == "S256"
        verifier = started.session_data["code_verifier"]
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        assert q["code_challenge"] == expected
        scopes = q["scope"].split()
        assert "offline_access" in scopes
        assert "Files.Read.All" in scopes
        assert "Sites.Read.All" in scopes
        assert "Files.ReadWrite.All" not in scopes

    def test_verifier_is_random_and_never_in_url(self) -> None:
        a = oauth.start(redirect_uri=REDIRECT, state="x")
        b = oauth.start(redirect_uri=REDIRECT, state="x")
        assert a.session_data["code_verifier"] != b.session_data["code_verifier"]
        assert a.session_data["code_verifier"] not in a.authorize_url
        assert 43 <= len(a.session_data["code_verifier"]) <= 128

    def test_write_requests_write_scopes(self) -> None:
        started = oauth.start(redirect_uri=REDIRECT, state="x", write=True)
        assert started.session_data["write"] is True
        scopes = _query(started.authorize_url)["scope"].split()
        assert "Files.ReadWrite.All" in scopes
        assert "Sites.ReadWrite.All" in scopes
        assert "Files.Read.All" not in scopes

    @pytest.mark.parametrize(
        ("configured", "kind", "expected"),
        [
            ("common", None, "common"),
            ("common", "personal", "consumers"),
            ("common", "business", "organizations"),
            ("organizations", "personal", "organizations"),
            ("contoso.onmicrosoft.com", "personal", "contoso.onmicrosoft.com"),
            ("contoso.onmicrosoft.com", None, "contoso.onmicrosoft.com"),
        ],
    )
    def test_tenant_by_kind(
        self,
        settings: Settings,
        configured: str,
        kind: str | None,
        expected: str,
    ) -> None:
        settings.SOURCES_ONEDRIVE_TENANT = configured
        started = oauth.start(redirect_uri=REDIRECT, state="x", kind=kind)
        assert urlsplit(started.authorize_url).path.split("/")[1] == expected
        assert started.session_data["tenant"] == expected

    def test_unknown_kind(self) -> None:
        with pytest.raises(oauth.OAuthError):
            oauth.start(redirect_uri=REDIRECT, state="x", kind="robot")

    def test_requires_client_id(self, settings: Settings) -> None:
        settings.SOURCES_ONEDRIVE_CLIENT_ID = ""
        with pytest.raises(oauth.OAuthError, match="CLIENT_ID"):
            oauth.start(redirect_uri=REDIRECT, state="x")


class TestMayWrite:
    @pytest.mark.parametrize(
        ("scope", "expected"),
        [
            ("Files.ReadWrite.All Sites.ReadWrite.All", True),
            ("https://graph.microsoft.com/Files.ReadWrite.All openid", True),
            ("files.readwrite.all", True),
            ("Files.Read.All Sites.Read.All", False),
            ("", False),
            (None, False),
        ],
    )
    def test_granted_scopes(
        self,
        scope: str | None,
        expected: bool,  # noqa: FBT001
    ) -> None:
        assert oauth.may_write(MemoryAccount({"scope": scope})) is expected

    def test_unreadable_credentials(self) -> None:
        assert oauth.may_write(object()) is False

    @pytest.mark.parametrize("write", [True, False])
    def test_refresh_asks_for_no_more_than_granted(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        write: bool,  # noqa: FBT001
    ) -> None:
        account = memory_account(graph_account, write=write)
        oauth.TokenManager(account).access_token()
        assert ("Files.ReadWrite.All" in account.credentials["scope"]) is write
        assert oauth.may_write(account) is write


class TestFinish:
    def test_personal_account(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        info = _sign_in(graph, graph_account, kind="personal")
        assert info.kind == "personal"
        assert info.tenant_id == conf.PERSONAL_TENANT_ID
        assert info.username == "test@outlook.com"
        assert info.name == "Markus Test"
        creds = info.credentials
        assert creds["refresh_token"] == graph_account.refresh_token
        assert creds["access_token"] in graph_account.access_tokens
        assert creds["expires_at"] > time.time() + 3000
        assert creds["user_id"] == graph_account.user_id
        assert creds["token_tenant"] == "consumers"
        token_request = graph.requests[-1]
        form = parse_qs(token_request.content.decode())
        assert form["grant_type"] == ["authorization_code"]
        assert form["client_secret"] == ["test-client-secret"]
        assert form["redirect_uri"] == [REDIRECT]
        assert "code_verifier" in form

    def test_personal_then_business_account(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
        graph_business_account: FakeAccount,
    ) -> None:
        personal = _sign_in(graph, graph_account)
        business = _sign_in(graph, graph_business_account)
        assert personal.kind == "personal"
        assert business.kind == "business"
        assert business.tenant_id == graph_business_account.tenant_id
        assert business.username == "user@contoso.com"
        assert (
            personal.credentials["refresh_token"]
            != business.credentials["refresh_token"]
        )

    def test_credentials_not_in_repr(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        info = _sign_in(graph, graph_account)
        assert info.credentials["refresh_token"] not in repr(info)

    def test_code_is_single_use(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        started = oauth.start(redirect_uri=REDIRECT, state="s")
        code = graph.issue_auth_code(graph_account)
        params = {"code": code, "state": "s"}
        oauth.finish(
            redirect_uri=REDIRECT,
            params=params,
            session_data=started.session_data,
            transport=graph.transport(),
        )
        with pytest.raises(oauth.OAuthError, match="invalid_grant"):
            oauth.finish(
                redirect_uri=REDIRECT,
                params=params,
                session_data=started.session_data,
                transport=graph.transport(),
            )

    def test_user_denied(self) -> None:
        with pytest.raises(oauth.OAuthError, match="access_denied"):
            oauth.finish(
                redirect_uri=REDIRECT,
                params={
                    "error": "access_denied",
                    "error_description": "The user cancelled.\nTrace ID: 1",
                },
                session_data={"code_verifier": "v"},
            )

    def test_missing_session_data(self) -> None:
        with pytest.raises(oauth.OAuthError, match="expired"):
            oauth.finish(
                redirect_uri=REDIRECT,
                params={"code": "c"},
                session_data={},
            )

    def test_wrong_client_id(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
        settings: Settings,
    ) -> None:
        started = oauth.start(redirect_uri=REDIRECT, state="s")
        settings.SOURCES_ONEDRIVE_CLIENT_ID = "other"
        with pytest.raises(oauth.OAuthError, match="invalid_client"):
            oauth.finish(
                redirect_uri=REDIRECT,
                params={"code": graph.issue_auth_code(graph_account)},
                session_data=started.session_data,
                transport=graph.transport(),
            )

    def test_admin_consent_response(self) -> None:
        with pytest.raises(oauth.AdminConsentGranted) as info:
            oauth.finish(
                redirect_uri=REDIRECT,
                params={"admin_consent": "True", "tenant": "tid-1", "state": "s"},
                session_data={},
            )
        assert info.value.tenant == "tid-1"

    def test_missing_refresh_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"access_token": "a", "id_token": "x"})

        with pytest.raises(oauth.OAuthError, match="refresh token"):
            oauth.finish(
                redirect_uri=REDIRECT,
                params={"code": "c"},
                session_data={"code_verifier": "v", "tenant": "common"},
                transport=httpx.MockTransport(handler),
            )

    def test_network_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        with pytest.raises(SourceUnavailable):
            oauth.finish(
                redirect_uri=REDIRECT,
                params={"code": "c"},
                session_data={"code_verifier": "v", "tenant": "common"},
                transport=httpx.MockTransport(handler),
            )


class TestAdminConsent:
    def test_url(self) -> None:
        url = oauth.admin_consent_url(redirect_uri=REDIRECT, state="s", tenant="tid")
        assert urlsplit(url).path == "/tid/v2.0/adminconsent"
        q = _query(url)
        assert q["client_id"] == "test-client-id"
        assert q["state"] == "s"
        assert "https://graph.microsoft.com/Files.Read.All" in q["scope"].split()
        assert not any("offline_access" in s for s in q["scope"].split())

    @pytest.mark.parametrize("tenant", ["", "common", "consumers"])
    def test_needs_organization(self, tenant: str) -> None:
        with pytest.raises(oauth.OAuthError):
            oauth.admin_consent_url(redirect_uri=REDIRECT, state="s", tenant=tenant)


class TestIdToken:
    def test_decode(self) -> None:
        payload = base64.urlsafe_b64encode(json.dumps({"tid": "t"}).encode()).rstrip(
            b"=",
        )
        assert oauth.decode_id_token(f"h.{payload.decode()}.s") == {"tid": "t"}

    @pytest.mark.parametrize("token", ["", "nodots", "a.!!!.b", "a.WzFd.b"])
    def test_invalid(self, token: str) -> None:
        with pytest.raises(oauth.OAuthError):
            oauth.decode_id_token(token)


class TestTokenManager:
    def test_uses_valid_access_token_without_refresh(self, graph: GraphMock) -> None:
        account = MemoryAccount(
            {
                "access_token": "at",
                "expires_at": time.time() + 3600,
                "refresh_token": "rt",
            },
        )
        assert (
            oauth.TokenManager(account, transport=graph.transport()).access_token()
            == "at"
        )
        assert graph.requests == []

    def test_refreshes_expired_token_and_stores_rotated_refresh_token(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
        graph_account: FakeAccount,
    ) -> None:
        old_refresh = graph_account.refresh_token
        manager = oauth.TokenManager(ms_account, transport=graph.transport())
        token = manager.access_token()
        assert token in graph_account.access_tokens
        stored = ms_account.credentials
        assert stored["access_token"] == token
        assert stored["refresh_token"] == graph_account.refresh_token != old_refresh
        assert ms_account.saves == 1
        # second call: cached
        assert manager.access_token() == token
        assert ms_account.saves == 1

    def test_refresh_near_expiry(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        account = MemoryAccount(
            {
                "access_token": "old",
                "expires_at": time.time() + 30,
                "refresh_token": graph_account.refresh_token,
            },
        )
        assert (
            oauth.TokenManager(account, transport=graph.transport()).access_token()
            != "old"
        )

    def test_revoked_raises_auth_expired(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
        graph_account: FakeAccount,
    ) -> None:
        graph.revoke(graph_account)
        with pytest.raises(AuthExpired, match="invalid_grant"):
            oauth.TokenManager(ms_account, transport=graph.transport()).access_token()

    def test_message_contains_no_token(
        self,
        graph: GraphMock,
        ms_account: MemoryAccount,
        graph_account: FakeAccount,
    ) -> None:
        graph.revoke(graph_account)
        with pytest.raises(AuthExpired) as info:
            oauth.TokenManager(ms_account, transport=graph.transport()).access_token()
        assert ms_account.credentials["refresh_token"] not in str(info.value)

    def test_no_credentials(self) -> None:
        with pytest.raises(AuthExpired):
            oauth.TokenManager(MemoryAccount({})).access_token()

    def test_undecryptable_credentials(self) -> None:
        class Broken:
            pk = None

            @property
            def credentials(self):
                raise ValueError("bad key")

        with pytest.raises(AuthExpired, match="cannot be read"):
            oauth.TokenManager(Broken()).access_token()

    def test_server_error_on_refresh_is_unavailable(self) -> None:
        transport = httpx.MockTransport(
            lambda r: httpx.Response(500, json={"error": "server_error"}),
        )
        account = MemoryAccount({"refresh_token": "rt"})
        with pytest.raises(SourceUnavailable):
            oauth.TokenManager(account, transport=transport).access_token()

    def test_refresh_skipped_if_other_thread_refreshed(self) -> None:
        account = MemoryAccount(
            {
                "access_token": "fresh",
                "expires_at": time.time() + 3600,
                "refresh_token": "rt",
            },
        )
        # "stale" was replaced in the meantime -> no network call needed
        transport = httpx.MockTransport(lambda r: pytest.fail("no refresh expected"))
        manager = oauth.TokenManager(account, transport=transport)
        assert manager.refresh(stale="stale") == "fresh"


@pytest.mark.django_db
class TestWithSourceAccount:
    def test_refreshed_credentials_are_encrypted_and_saved(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        from sources.models import SourceAccount

        info = _sign_in(graph, graph_account)
        account = SourceAccount.objects.create(
            adapter_type="onedrive",
            name=info.name,
            kind=info.kind,
            tenant_id=info.tenant_id,
            username=info.username,
        )
        creds = info.credentials
        creds["expires_at"] = 0
        account.credentials = creds
        account.save()
        token = oauth.TokenManager(account, transport=graph.transport()).access_token()
        account.refresh_from_db()
        assert account.credentials["access_token"] == token
        assert account.credentials["refresh_token"] == graph_account.refresh_token
        assert graph_account.refresh_token not in account.encrypted_credentials
