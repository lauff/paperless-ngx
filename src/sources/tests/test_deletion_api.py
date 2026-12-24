"""REST API of deleting files with their documents (#194)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import Permission
from rest_framework.test import APIClient

from paperless_testing.factories import DocumentFactory
from sources.models import DeletedFile
from sources.models import SourceDrive
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from documents.models import Document

API = "/api/sources"
DELETIONS = f"{API}/file-deletions/"
Status = DeletedFile.Status


@pytest.fixture
def client(admin_user) -> APIClient:
    client = APIClient()
    client.force_authenticate(admin_user)
    return client


@pytest.fixture
def deleting(cloud: Cloud) -> Cloud:
    cloud.set_mode("move_rename_delete")
    return cloud


def sources_of(client: APIClient, document: Document) -> dict:
    return client.get(f"{API}/documents/{document.pk}/").data


class TestTrashFolder:
    @pytest.fixture
    def drive(self) -> SourceDrive:
        return SourceDriveFactory(account=SourceAccountFactory(adapter_type="local"))

    def patch(self, client: APIClient, drive: SourceDrive, **data):
        return client.patch(f"{API}/drives/{drive.pk}/", data, format="json")

    def test_switched_on_with_the_mode(
        self,
        client: APIClient,
        drive: SourceDrive,
    ) -> None:
        response = self.patch(client, drive, mode="move_rename")
        assert response.data["trash_folder"] == ""
        response = self.patch(client, drive, mode="move_rename_delete")
        assert response.data["trash_folder"] == "/.paperless-trash"

    def test_switched_off(self, client: APIClient, drive: SourceDrive) -> None:
        data = {"mode": "move_rename_delete", "trash_folder": ""}
        assert self.patch(client, drive, **data).data["trash_folder"] == ""
        # Selecting the same mode again does not switch it on
        response = self.patch(client, drive, mode="move_rename_delete")
        assert response.data["trash_folder"] == ""

    def test_own_folder_stays(self, client: APIClient, drive: SourceDrive) -> None:
        response = self.patch(client, drive, trash_folder="Archive/Bin/")
        assert response.data["trash_folder"] == "/Archive/Bin"
        response = self.patch(client, drive, mode="move_rename_delete")
        assert response.data["trash_folder"] == "/Archive/Bin"

    @pytest.mark.parametrize("folder", ["/", "/../x", "/A/../..", "/a:b", "/con"])
    def test_invalid(
        self,
        client: APIClient,
        drive: SourceDrive,
        folder: str,
    ) -> None:
        response = self.patch(client, drive, trash_folder=folder)
        assert response.status_code == 400
        assert "trash_folder" in response.data

    def test_folder_with_indexed_files(
        self,
        client: APIClient,
        cloud: Cloud,
    ) -> None:
        cloud.indexed("/Bin/Sub/a.pdf")
        SourceDrive.objects.update(external_id="x")
        cloud.drive.account.adapter_type = "local"
        cloud.drive.account.save()
        response = self.patch(client, cloud.drive, trash_folder="/bin")
        assert response.status_code == 400
        assert "indexed files" in response.data["trash_folder"][0]
        assert self.patch(client, cloud.drive, trash_folder="/Bi").status_code == 200

    def test_not_with_a_recycle_bin(self, client: APIClient, cloud: Cloud) -> None:
        response = self.patch(client, cloud.drive, trash_folder="/Bin")
        assert response.status_code == 400
        response = self.patch(client, cloud.drive, mode="move_rename_delete")
        assert response.data["trash_folder"] == ""

    def test_new_source(self, client: APIClient, tmp_path) -> None:
        account = SourceAccountFactory(adapter_type="local")
        response = client.post(
            f"{API}/drives/",
            {
                "account": account.pk,
                "external_id": str(tmp_path),
                "name": "Server",
                "kind": "local",
                "mode": "move_rename_delete",
            },
            format="json",
        )
        assert response.status_code == 201, response.data
        assert response.data["trash_folder"] == "/.paperless-trash"


class TestDocument:
    def test_what_deleting_does(self, client: APIClient, cloud: Cloud) -> None:
        stored = DocumentFactory()
        document = cloud.indexed("/a.pdf")
        assert sources_of(client, stored)["on_delete"] == "keep"
        assert sources_of(client, document)["on_delete"] == "keep"
        cloud.set_mode("move_rename_delete")
        assert sources_of(client, stored)["on_delete"] == "keep"
        data = sources_of(client, document)
        assert (data["on_delete"], data["deleted_file"]) == ("recycle_bin", None)

    def test_selection(self, client: APIClient, deleting: Cloud) -> None:
        stored = DocumentFactory()
        first, second = deleting.indexed("/a.pdf"), deleting.indexed("/b.pdf", b"b")
        other = SourceDriveFactory(
            account=SourceAccountFactory(adapter_type="local"),
            mode="move_rename_delete",
        )
        second.source_locations.update(drive=other)
        response = client.post(
            f"{API}/documents/indexed/",
            {"documents": [stored.pk, first.pk, second.pk]},
            format="json",
        )
        assert response.data["deleted_with_file"] == [first.pk, second.pk]
        assert response.data["deleted_for_good"] == [second.pk]
        SourceDrive.objects.update(mode="move_rename")
        response = client.post(
            f"{API}/documents/indexed/",
            {"documents": [first.pk, second.pk]},
            format="json",
        )
        assert response.data["deleted_with_file"] == []

    def test_restored_by_hand(self, client: APIClient, deleting: Cloud) -> None:
        document = deleting.indexed("/a.pdf")
        deleting.delete(document)
        deleting.work()
        CloudAdapter.by_hand = True
        deleting.restore(document)
        deleting.work()
        state = sources_of(client, document)["deleted_file"]
        assert (state["status"], state["place"]) == ("failed", "recycle_bin")
        assert "Restore it there" in state["error"]
        assert state["can_retry"] is True
        CloudAdapter.by_hand = False
        url = f"{API}/documents/{document.pk}/deleted-file/retry/"
        assert client.post(url).data["status"] == "queued"
        deleting.work()
        assert deleting.paths == ["/a.pdf"]
        assert sources_of(client, document)["deleted_file"] is None
        response = client.post(url)
        assert response.status_code == 409
        assert response.data["code"] == "no_deleted_file"

    def test_retry_needs_the_right_to_change(
        self,
        deleting: Cloud,
        django_user_model,
    ) -> None:
        document = deleting.indexed("/a.pdf")
        user = django_user_model.objects.create_user("reader")
        user.user_permissions.add(Permission.objects.get(codename="view_document"))
        client = APIClient()
        client.force_authenticate(user)
        url = f"{API}/documents/{document.pk}/deleted-file/retry/"
        assert client.post(url).status_code == 403


class TestLargeDeletions:
    @pytest.fixture
    def documents(self, deleting: Cloud, settings: SettingsWrapper) -> list[Document]:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        documents = [deleting.indexed(f"/{name}.pdf", name.encode()) for name in "abc"]
        for document in documents:
            deleting.delete(document)
        deleting.work()
        assert deleting.paths == ["/a.pdf", "/b.pdf", "/c.pdf"]
        return documents

    def test_list(self, client: APIClient, documents: list[Document]) -> None:
        data = client.get(DELETIONS).data
        assert data["count"] == 3
        first = data["results"][0]
        assert first["document"] == documents[0].pk
        assert first["path"] == "/a.pdf"
        assert first["removes_to"] == "recycle_bin"
        assert first["status"] == "confirm"
        assert client.get(DELETIONS, {"status": "failed"}).data["count"] == 0
        assert client.get(f"{DELETIONS}summary/").data == {
            "waiting": 3,
            "failed": 0,
            "limit": 1,
        }

    def test_confirm_and_reject(
        self,
        client: APIClient,
        cloud: Cloud,
        documents: list[Document],
    ) -> None:
        response = client.post(
            f"{DELETIONS}reject/",
            {"documents": [documents[0].pk]},
            format="json",
        )
        assert response.data == {"count": 1}
        response = client.post(f"{DELETIONS}confirm/", {"all": True}, format="json")
        assert response.data == {"count": 2}
        cloud.work()
        assert cloud.paths == ["/a.pdf"]
        assert client.get(DELETIONS).data["count"] == 0

    def test_failed(
        self,
        client: APIClient,
        cloud: Cloud,
        documents: list[Document],
    ) -> None:
        for name in "abc":
            cloud.backend.modify(f"/{name}.pdf", b"changed since")
        client.post(f"{DELETIONS}confirm/", {"all": True}, format="json")
        cloud.work()
        data = client.get(DELETIONS, {"status": "failed"}).data
        assert data["count"] == 3
        assert "changed" in data["results"][0]["error"]
        response = client.post(
            f"{DELETIONS}dismiss/",
            {"documents": [documents[0].pk]},
            format="json",
        )
        assert response.data == {"count": 1}
        response = client.post(f"{DELETIONS}retry/", {"all": True}, format="json")
        assert response.data == {"count": 2}
        cloud.work()  # still changed
        assert client.get(f"{DELETIONS}summary/").data["failed"] == 2
        assert cloud.paths == ["/a.pdf", "/b.pdf", "/c.pdf"]

    def test_only_for_admins(self, django_user_model) -> None:
        client = APIClient()
        client.force_authenticate(django_user_model.objects.create_user("user"))
        assert client.get(DELETIONS).status_code == 403
        response = client.post(f"{DELETIONS}confirm/", {"all": True}, format="json")
        assert response.status_code == 403
