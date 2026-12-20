"""Tests of the Graph fake itself, so the Graph adapter tests can rely on it."""

from __future__ import annotations

import json

import httpx
import pytest

from sources.hashing import quickxor_bytes
from sources_onedrive.tests.graph_mock import GRAPH
from sources_onedrive.tests.graph_mock import LOGIN
from sources_onedrive.tests.graph_mock import FakeAccount
from sources_onedrive.tests.graph_mock import FakeGraphDrive
from sources_onedrive.tests.graph_mock import GraphMock


def delta_all(client: httpx.Client, url: str) -> tuple[list[dict], str]:
    items: list[dict] = []
    while True:
        response = client.get(url)
        assert response.status_code == 200, response.text
        body = response.json()
        items.extend(body["value"])
        if "@odata.nextLink" in body:
            url = body["@odata.nextLink"]
            continue
        return items, body["@odata.deltaLink"]


def names(items: list[dict]) -> set[str]:
    return {i.get("name") for i in items if "deleted" not in i}


class TestAuth:
    def test_requires_bearer_token(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        with graph.client() as client:
            response = client.get(f"{GRAPH}/me")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "InvalidAuthenticationToken"

    def test_authorization_code_then_refresh_with_rotation(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        code = graph.issue_auth_code(graph_account)
        with graph.client() as client:
            r1 = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={
                    "client_id": graph.client_id,
                    "grant_type": "authorization_code",
                    "code": code,
                },
            )
            assert r1.status_code == 200
            tokens = r1.json()
            assert tokens["token_type"] == "Bearer"
            me = client.get(
                f"{GRAPH}/me",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            assert me.json()["userPrincipalName"] == "test@outlook.com"
            # code can be used only once
            again = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={
                    "client_id": graph.client_id,
                    "grant_type": "authorization_code",
                    "code": code,
                },
            )
            assert again.json()["error"] == "invalid_grant"
            r2 = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={
                    "client_id": graph.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                },
            )
            assert r2.status_code == 200
            assert r2.json()["refresh_token"] != tokens["refresh_token"]
            old = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={
                    "client_id": graph.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                },
            )
            assert old.status_code == 400

    def test_id_token_claims(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        import base64

        with graph.client() as client:
            tokens = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={
                    "client_id": graph.client_id,
                    "grant_type": "authorization_code",
                    "code": graph.issue_auth_code(graph_account),
                },
            ).json()
        payload = tokens["id_token"].split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)),
        )
        assert claims["tid"] == graph_account.tenant_id
        assert claims["preferred_username"] == graph_account.upn

    def test_revoked_and_expired(
        self,
        graph: GraphMock,
        graph_account: FakeAccount,
        graph_client: httpx.Client,
    ) -> None:
        assert graph_client.get(f"{GRAPH}/me").status_code == 200
        graph.expire_access_tokens()
        assert graph_client.get(f"{GRAPH}/me").status_code == 401
        graph.revoke(graph_account)
        with graph.client() as client:
            r = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={
                    "client_id": graph.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": graph_account.refresh_token,
                },
            )
        assert r.json()["error"] == "invalid_grant"

    def test_unknown_client_and_grant(self, graph: GraphMock) -> None:
        with graph.client() as client:
            r = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={"client_id": "nope", "grant_type": "refresh_token"},
            )
            assert r.json()["error"] == "invalid_client"
            r = client.post(
                f"{LOGIN}/common/oauth2/v2.0/token",
                data={"client_id": graph.client_id, "grant_type": "password"},
            )
            assert r.json()["error"] == "unsupported_grant_type"


class TestDrivesAndSites:
    def test_me_drive(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_client.get(f"{GRAPH}/me/drive").json()
        assert drive["id"] == graph_account.drive.id
        assert drive["driveType"] == "personal"
        assert (
            graph_client.get(f"{GRAPH}/me/drives").json()["value"][0]["id"]
            == drive["id"]
        )
        assert (
            graph_client.get(f"{GRAPH}/drives/{drive['id']}").json()["name"]
            == "OneDrive"
        )
        assert graph_client.get(f"{GRAPH}/drives/unknown").status_code == 404

    def test_sharepoint_sites_and_libraries(
        self,
        graph: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        token = graph.issue_access_token(graph_business_account)
        with graph.client(headers={"Authorization": f"Bearer {token}"}) as client:
            assert client.get(f"{GRAPH}/me/drive").json()["driveType"] == "business"
            sites = client.get(f"{GRAPH}/sites", params={"search": "hr"}).json()[
                "value"
            ]
            assert [s["name"] for s in sites] == ["HR"]
            by_path = client.get(
                f"{GRAPH}/sites/contoso.sharepoint.com:/sites/HR",
            ).json()
            assert by_path["id"] == sites[0]["id"]
            libs = client.get(f"{GRAPH}/sites/{sites[0]['id']}/drives").json()["value"]
            assert [d["name"] for d in libs] == ["Documents", "Policies"]
            assert all(d["driveType"] == "documentLibrary" for d in libs)
            assert (
                libs[0]["webUrl"]
                == "https://contoso.sharepoint.com/sites/HR/Shared%20Documents"
            )
            # a library is a drive of its own
            assert (
                client.get(f"{GRAPH}/drives/{libs[1]['id']}/root/delta").status_code
                == 200
            )
            assert client.get(f"{GRAPH}/sites/nope/drives").status_code == 404
            assert (
                client.get(
                    f"{GRAPH}/sites/contoso.sharepoint.com:/sites/None",
                ).status_code
                == 404
            )


class TestItemsAndDownload:
    def test_item_metadata(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        item_id = drive.create("/Finance/2024/Rechnung März.pdf", b"%PDF content")
        item = graph_client.get(f"{GRAPH}/me/drive/items/{item_id}").json()
        assert item["name"] == "Rechnung März.pdf"
        assert item["size"] == len(b"%PDF content")
        assert item["file"]["mimeType"] == "application/pdf"
        assert item["file"]["hashes"]["quickXorHash"] == quickxor_bytes(b"%PDF content")
        assert item["parentReference"]["path"] == "/drive/root:/Finance/2024"
        assert "@microsoft.graph.downloadUrl" in item
        by_path = graph_client.get(
            f"{GRAPH}/me/drive/root:/Finance/2024/Rechnung März.pdf",
        ).json()
        assert by_path["id"] == item_id
        children = graph_client.get(f"{GRAPH}/me/drive/root:/Finance:/children").json()[
            "value"
        ]
        assert [c["name"] for c in children] == ["2024"]
        assert "folder" in children[0]

    def test_business_drive_has_sha256(
        self,
        graph: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        drive = graph_business_account.drive
        item_id = drive.create("/a.pdf", b"x")
        token = graph.issue_access_token(graph_business_account)
        with graph.client(headers={"Authorization": f"Bearer {token}"}) as client:
            item = client.get(f"{GRAPH}/drives/{drive.id}/items/{item_id}").json()
        assert "sha256Hash" in item["file"]["hashes"]

    def test_download_redirect_without_auth_header(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        item_id = graph_account.drive.create("/a.pdf", b"0123456789")
        raw = graph_client.get(
            f"{GRAPH}/me/drive/items/{item_id}/content",
            follow_redirects=False,
        )
        assert raw.status_code == 302
        # httpx drops the Authorization header on cross-origin redirects
        followed = graph_client.get(f"{GRAPH}/me/drive/items/{item_id}/content")
        assert followed.content == b"0123456789"
        with_auth = graph_client.get(raw.headers["Location"])
        assert with_auth.status_code == 401
        with httpx.Client(transport=graph_client._transport) as anon:
            ranged = anon.get(raw.headers["Location"], headers={"Range": "bytes=2-5"})
            assert ranged.status_code == 206
            assert ranged.content == b"2345"
            assert (
                anon.get(
                    raw.headers["Location"],
                    headers={"Range": "bytes=50-"},
                ).status_code
                == 416
            )

    def test_download_url_expires_with_new_version(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        item_id = graph_account.drive.create("/a.pdf", b"v1")
        url = graph_client.get(f"{GRAPH}/me/drive/items/{item_id}").json()[
            "@microsoft.graph.downloadUrl"
        ]
        graph_account.drive.modify("/a.pdf", b"v2")
        with httpx.Client(transport=graph_client._transport) as anon:
            assert anon.get(url).status_code == 404

    def test_missing_item(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        item_id = graph_account.drive.create("/a.pdf", b"x")
        graph_account.drive.delete("/a.pdf")
        response = graph_client.get(f"{GRAPH}/me/drive/items/{item_id}")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "itemNotFound"
        assert (
            graph_client.get(f"{GRAPH}/me/drive/items/{item_id}/content").status_code
            == 404
        )


class TestDelta:
    def test_initial_full_listing_with_paging(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.page_size = 3
        for i in range(7):
            drive.create(f"/Folder{i % 2}/file{i}.pdf", b"%d" % i)
        items, delta_link = delta_all(graph_client, f"{GRAPH}/me/drive/root/delta")
        assert {f"file{i}.pdf" for i in range(7)} <= names(items)
        assert {"Folder0", "Folder1", "root"} <= names(items)
        assert "token=" in delta_link
        # parents come before children
        seen: set[str] = set()
        for item in items:
            parent = item["parentReference"].get("id")
            assert parent is None or parent in seen
            seen.add(item["id"])

    def test_no_path_in_delta(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        graph_account.drive.create("/a/b.pdf", b"x")
        items, _ = delta_all(graph_client, f"{GRAPH}/me/drive/root/delta")
        assert all("path" not in i["parentReference"] for i in items)

    def test_incremental_changes(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/keep.pdf", b"k")
        drive.create("/edit.pdf", b"e1")
        drive.create("/gone.pdf", b"g")
        _, link = delta_all(graph_client, f"{GRAPH}/me/drive/root/delta")
        unchanged, link = delta_all(graph_client, link)
        assert unchanged == []
        drive.modify("/edit.pdf", b"e2")
        gone_id = drive.find("/gone.pdf").id
        drive.delete("/gone.pdf")
        drive.create("/new.pdf", b"n")
        items, link = delta_all(graph_client, link)
        assert "keep.pdf" not in names(items)
        assert {"edit.pdf", "new.pdf"} <= names(items)
        deleted = [i for i in items if "deleted" in i]
        assert [d["id"] for d in deleted] == [gone_id]
        edited = next(i for i in items if i.get("name") == "edit.pdf")
        assert edited["cTag"].endswith(',2"')

    def test_folder_rename_reports_only_the_folder(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Old/a.pdf", b"a")
        drive.create("/Old/Sub/b.pdf", b"b")
        _, link = delta_all(graph_client, f"{GRAPH}/me/drive/root/delta")
        drive.move("/Old", "/New")
        items, _ = delta_all(graph_client, link)
        assert [i["name"] for i in items] == ["New"]
        assert drive.files().keys() == {"/New/a.pdf", "/New/Sub/b.pdf"}

    def test_file_move_keeps_id(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        item_id = drive.create("/In/a.pdf", b"a")
        _, link = delta_all(graph_client, f"{GRAPH}/me/drive/root/delta")
        drive.move("/In/a.pdf", "/Out/b.pdf")
        items, _ = delta_all(graph_client, link)
        moved = next(i for i in items if i["id"] == item_id)
        assert moved["name"] == "b.pdf"
        assert moved["parentReference"]["id"] == drive.find("/Out").id

    @pytest.mark.parametrize("report_children", [True, False])
    def test_folder_delete(self, graph: GraphMock, report_children: bool) -> None:  # noqa: FBT001
        drive = FakeGraphDrive(report_deleted_children=report_children)
        account = graph.add_account(drive=drive)
        token = graph.issue_access_token(account)
        drive.create("/F/a.pdf", b"a")
        drive.create("/F/b.pdf", b"b")
        with graph.client(headers={"Authorization": f"Bearer {token}"}) as client:
            _, link = delta_all(client, f"{GRAPH}/me/drive/root/delta")
            drive.delete("/F")
            items, _ = delta_all(client, link)
        assert all("deleted" in i for i in items)
        assert len(items) == (3 if report_children else 1)

    def test_expired_token_is_410(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        graph_account.drive.create("/a.pdf", b"a")
        _, link = delta_all(graph_client, f"{GRAPH}/me/drive/root/delta")
        graph_account.drive.expire_tokens()
        response = graph_client.get(link)
        assert response.status_code == 410
        assert response.json()["error"]["code"] == "resyncRequired"
        assert (
            graph_client.get(f"{GRAPH}/me/drive/root/delta?token=garbage").status_code
            == 400
        )

    def test_token_latest(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        graph_account.drive.create("/old.pdf", b"o")
        body = graph_client.get(
            f"{GRAPH}/me/drive/root/delta",
            params={"token": "latest"},
        ).json()
        assert body["value"] == []
        graph_account.drive.create("/new.pdf", b"n")
        items, _ = delta_all(graph_client, body["@odata.deltaLink"])
        assert "new.pdf" in names(items)
        assert "old.pdf" not in names(items)

    def test_folder_scoped_delta(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Scope/in.pdf", b"i")
        drive.create("/Other/out.pdf", b"o")
        folder = drive.find("/Scope").id
        items, link = delta_all(graph_client, f"{GRAPH}/me/drive/items/{folder}/delta")
        assert names(items) == {"Scope", "in.pdf"}
        drive.create("/Other/out2.pdf", b"o")
        drive.create("/Scope/in2.pdf", b"i")
        items, _ = delta_all(graph_client, link)
        assert "out2.pdf" not in names(items)
        assert "in2.pdf" in names(items)


class TestUpload:
    def test_simple_upload_conflict_behaviors(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Inbox/scan.pdf", b"existing")
        url = f"{GRAPH}/me/drive/root:/Inbox/scan.pdf:/content"
        renamed = graph_client.put(
            url,
            params={"@microsoft.graph.conflictBehavior": "rename"},
            content=b"new",
        )
        assert renamed.status_code == 201
        assert renamed.json()["name"] == "scan 1.pdf"
        failed = graph_client.put(
            url,
            params={"@microsoft.graph.conflictBehavior": "fail"},
            content=b"new",
        )
        assert failed.status_code == 409
        assert drive.files()["/Inbox/scan.pdf"] == b"existing"
        replaced = graph_client.put(
            url,
            params={"@microsoft.graph.conflictBehavior": "replace"},
            content=b"over",
        )
        assert replaced.status_code == 200
        assert drive.files()["/Inbox/scan.pdf"] == b"over"

    def test_upload_creates_missing_folders_and_by_parent_id(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        r = graph_client.put(
            f"{GRAPH}/me/drive/root:/New/Deep/a.pdf:/content",
            content=b"a",
        )
        assert r.status_code == 201
        parent = drive.find("/New/Deep").id
        r = graph_client.put(
            f"{GRAPH}/me/drive/items/{parent}:/b.pdf:/content",
            content=b"b",
        )
        assert r.status_code == 201
        assert drive.files() == {"/New/Deep/a.pdf": b"a", "/New/Deep/b.pdf": b"b"}
        assert (
            graph_client.put(
                f"{GRAPH}/me/drive/items/missing:/b.pdf:/content",
                content=b"b",
            ).status_code
            == 404
        )

    def test_upload_session_in_chunks(
        self,
        graph_client: httpx.Client,
        graph_account: FakeAccount,
    ) -> None:
        drive = graph_account.drive
        drive.create("/Inbox/big.pdf", b"old")
        session = graph_client.post(
            f"{GRAPH}/me/drive/root:/Inbox/big.pdf:/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": "rename"}},
        ).json()
        data = bytes(range(256)) * 40
        chunk = 4000
        with httpx.Client(transport=graph_client._transport) as anon:
            bad = anon.put(
                session["uploadUrl"],
                content=data[10:20],
                headers={"Content-Range": f"bytes 10-19/{len(data)}"},
            )
            assert bad.status_code == 416
            for start in range(0, len(data), chunk):
                part = data[start : start + chunk]
                r = anon.put(
                    session["uploadUrl"],
                    content=part,
                    headers={
                        "Content-Range": f"bytes {start}-{start + len(part) - 1}/{len(data)}",
                    },
                )
                if start + chunk < len(data):
                    assert r.status_code == 202
                    assert r.json()["nextExpectedRanges"] == [f"{start + chunk}-"]
            assert r.status_code == 201
            assert r.json()["name"] == "big 1.pdf"
            assert (
                anon.put(
                    session["uploadUrl"],
                    content=b"x",
                    headers={"Content-Range": "bytes 0-0/1"},
                ).status_code
                == 404
            )
        assert drive.files()["/Inbox/big 1.pdf"] == data
        assert drive.files()["/Inbox/big.pdf"] == b"old"

    def test_cancel_upload_session(self, graph_client: httpx.Client) -> None:
        session = graph_client.post(
            f"{GRAPH}/me/drive/root:/x.pdf:/createUploadSession",
            json={},
        ).json()
        with httpx.Client(transport=graph_client._transport) as anon:
            assert anon.delete(session["uploadUrl"]).status_code == 204
            assert (
                anon.put(
                    session["uploadUrl"],
                    content=b"x",
                    headers={"Content-Range": "bytes 0-0/1"},
                ).status_code
                == 404
            )


class TestInjectedFailures:
    def test_throttling_with_retry_after(
        self,
        graph: GraphMock,
        graph_client: httpx.Client,
    ) -> None:
        graph.inject(429, times=2, retry_after=3)
        for _ in range(2):
            r = graph_client.get(f"{GRAPH}/me")
            assert r.status_code == 429
            assert r.headers["Retry-After"] == "3"
            assert r.json()["error"]["code"] == "TooManyRequests"
        assert graph_client.get(f"{GRAPH}/me").status_code == 200

    def test_match_by_path_and_predicate(
        self,
        graph: GraphMock,
        graph_client: httpx.Client,
    ) -> None:
        graph.inject(503, match=r"/delta$")
        assert graph_client.get(f"{GRAPH}/me").status_code == 200
        assert graph_client.get(f"{GRAPH}/me/drive/root/delta").status_code == 503
        graph.inject(500, match=lambda r: r.method == "PUT", code="custom")
        r = graph_client.put(f"{GRAPH}/me/drive/root:/a.pdf:/content", content=b"a")
        assert r.json()["error"]["code"] == "custom"

    def test_requests_are_recorded(
        self,
        graph: GraphMock,
        graph_client: httpx.Client,
    ) -> None:
        graph_client.get(f"{GRAPH}/me")
        assert [str(r.url) for r in graph.requests] == [f"{GRAPH}/me"]

    def test_unknown_routes(self, graph: GraphMock, graph_client: httpx.Client) -> None:
        assert graph_client.get("https://elsewhere.invalid/x").status_code == 404
        assert (
            graph_client.get("https://graph.microsoft.com/beta/me").status_code == 400
        )
        assert graph_client.get(f"{GRAPH}/users").status_code == 400
        assert graph_client.delete(f"{GRAPH}/me/drive/root").status_code == 400


class TestPytestHttpxIntegration:
    def test_routes_all_httpx_traffic(self, graph_httpx: GraphMock) -> None:
        account = graph_httpx.add_account()
        token = graph_httpx.issue_access_token(account)
        response = httpx.get(
            f"{GRAPH}/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.json()["id"] == account.user_id
