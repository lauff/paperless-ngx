"""Listing drives and SharePoint libraries, connecting accounts (#25, #27)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from sources.connect import AccountInfo
from sources.connect import AuthStart
from sources.connect import AvailableDrive
from sources.connect import FolderEntry
from sources.exceptions import AuthExpired
from sources_onedrive import discovery
from sources_onedrive.adapter import OneDriveAdapter
from sources_onedrive.client import GraphClient
from sources_onedrive.oauth import AdminConsentGranted
from sources_onedrive.oauth import OAuthError

if TYPE_CHECKING:
    from sources_onedrive.tests.fakes import MemoryAccount
    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import GraphMock

REDIRECT = "https://paperless.example.com/api/sources/oauth/callback/"


@pytest.fixture
def personal(graph: GraphMock, ms_account: MemoryAccount):
    with GraphClient(ms_account, transport=graph.transport()) as client:
        yield client


@pytest.fixture
def business(graph: GraphMock, ms_business_account: MemoryAccount):
    with GraphClient(ms_business_account, transport=graph.transport()) as client:
        yield client


class TestListDrives:
    def test_personal_account_has_one_onedrive(
        self,
        personal: GraphClient,
        graph_account: FakeAccount,
    ) -> None:
        drives = discovery.list_drives(personal)
        assert drives == [
            discovery.DriveInfo(
                external_id=graph_account.drive.id,
                name="OneDrive",
                kind="onedrive",
                web_url=graph_account.drive.web_url,
            ),
        ]

    def test_business_account_with_followed_site(
        self,
        business: GraphClient,
        graph: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        graph_business_account.followed_sites.append(graph.sites[0])
        drives = discovery.list_drives(business)
        kinds = [(d.kind, d.name, d.site_name) for d in drives]
        assert kinds == [
            ("onedrive", "OneDrive", ""),
            ("sharepoint", "Documents", "HR"),
            ("sharepoint", "Policies", "HR"),
        ]
        assert drives[1].web_url == (
            "https://contoso.sharepoint.com/sites/HR/Shared%20Documents"
        )

    def test_extra_drives_without_duplicates(
        self,
        personal: GraphClient,
        graph_account: FakeAccount,
    ) -> None:
        from sources_onedrive.tests.graph_mock import FakeGraphDrive

        extra = FakeGraphDrive(name="Second")
        graph_account.extra_drives.append(extra)
        ids = [d.external_id for d in discovery.list_drives(personal)]
        assert ids == [graph_account.drive.id, extra.id]

    def test_search_sites(self, business: GraphClient, graph: GraphMock) -> None:
        graph.add_site("Finance", libraries=("Documents",))
        drives = discovery.list_drives(business, search="fin")
        assert [(d.site_name, d.name) for d in drives] == [("Finance", "Documents")]

    def test_search_by_pasted_url(
        self,
        business: GraphClient,
        graph: GraphMock,
    ) -> None:
        drives = discovery.list_drives(
            business,
            search="https://contoso.sharepoint.com/sites/HR/Shared%20Documents/Forms/AllItems.aspx",
        )
        assert {d.name for d in drives} == {"Documents", "Policies"}

    @pytest.mark.parametrize(
        "url",
        [
            "https://contoso.sharepoint.com/sites/Nope/x",
            "https://example.com/sites/HR",
            "https://contoso.sharepoint.com/",
        ],
    )
    def test_unknown_urls_find_nothing(self, business: GraphClient, url: str) -> None:
        assert discovery.list_drives(business, search=url) == []

    def test_site_search_errors_are_tolerated(
        self,
        personal: GraphClient,
        graph: GraphMock,
    ) -> None:
        graph.inject(403, match=r"/sites$", code="accessDenied")
        assert discovery.list_drives(personal, search="x") == []

    def test_unlistable_site_libraries_are_skipped(
        self,
        business: GraphClient,
        graph: GraphMock,
    ) -> None:
        graph.inject(403, match=r"/drives$", code="accessDenied")
        assert discovery.list_drives(business, search="HR") == []


class TestListFolders:
    def test_root_and_sub_folders(
        self,
        personal: GraphClient,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/b Folder/x.pdf", b"x")
        drive.create("/A Folder/Sub/y.pdf", b"y")
        drive.create("/file.pdf", b"f")
        assert discovery.list_folders(personal, drive.id) == [
            discovery.FolderInfo("A Folder", "/A Folder"),
            discovery.FolderInfo("b Folder", "/b Folder"),
        ]
        assert discovery.list_folders(personal, drive.id, "/A Folder/") == [
            discovery.FolderInfo("Sub", "/A Folder/Sub"),
        ]

    def test_unicode_path(
        self,
        personal: GraphClient,
        graph_account: FakeAccount,
    ) -> None:
        graph_account.drive.create("/Ü Ordner/März/a.pdf", b"a")
        assert discovery.list_folders(
            personal,
            graph_account.drive.id,
            "/Ü Ordner",
        ) == [
            discovery.FolderInfo("März", "/Ü Ordner/März"),
        ]


class TestAdapterClassMethods:
    """The generic connect views (sources.connect) call these."""

    def test_start_and_finish_auth(
        self,
        graph_httpx: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        started = OneDriveAdapter.start_auth(
            redirect_uri=REDIRECT,
            state="st",
            kind="business",
        )
        assert isinstance(started, AuthStart)
        assert urlsplit(started.authorize_url).path.startswith("/organizations/")
        assert parse_qs(urlsplit(started.authorize_url).query)["state"] == ["st"]
        info = OneDriveAdapter.finish_auth(
            redirect_uri=REDIRECT,
            params={"code": graph_httpx.issue_auth_code(graph_business_account)},
            session_data=started.session_data,
        )
        assert isinstance(info, AccountInfo)
        assert info.kind == "business"
        assert info.username == "user@contoso.com"
        assert info.tenant_id == graph_business_account.tenant_id
        assert info.credentials["refresh_token"]

    def test_finish_auth_errors_are_value_errors(self) -> None:
        with pytest.raises(ValueError, match="access_denied"):
            OneDriveAdapter.finish_auth(
                redirect_uri=REDIRECT,
                params={"error": "access_denied"},
                session_data={},
            )
        with pytest.raises(ValueError, match="Admin consent granted") as info:
            OneDriveAdapter.finish_auth(
                redirect_uri=REDIRECT,
                params={"admin_consent": "True", "tenant": "t"},
                session_data={},
            )
        assert isinstance(info.value, AdminConsentGranted)
        assert isinstance(info.value, OAuthError)

    def test_admin_consent_url(self) -> None:
        url = OneDriveAdapter.admin_consent_url(
            redirect_uri=REDIRECT,
            state="s",
            tenant="contoso.onmicrosoft.com",
        )
        assert "/contoso.onmicrosoft.com/v2.0/adminconsent" in url

    def test_list_available_drives(
        self,
        graph_httpx: GraphMock,
        ms_business_account: MemoryAccount,
    ) -> None:
        drives = OneDriveAdapter.list_available_drives(ms_business_account)
        assert all(isinstance(d, AvailableDrive) for d in drives)
        assert [d.kind for d in drives] == ["onedrive"]
        found = OneDriveAdapter.list_available_drives(ms_business_account, search="HR")
        assert {(d.kind, d.site_name) for d in found} == {("sharepoint", "HR")}

    def test_list_folders(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        ms_account: MemoryAccount,
    ) -> None:
        graph_account.drive.create("/Scans/a.pdf", b"a")
        folders = OneDriveAdapter.list_folders(ms_account, graph_account.drive.id)
        assert folders == [FolderEntry(name="Scans", path="/Scans")]

    def test_revoked_account(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        ms_account: MemoryAccount,
    ) -> None:
        graph_httpx.revoke(graph_account)
        with pytest.raises(AuthExpired):
            OneDriveAdapter.list_available_drives(ms_account)
