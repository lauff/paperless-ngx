"""REST API and settings of the file operations (#47, #191)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import Permission
from rest_framework.test import APIClient

from paperless_testing.factories import DocumentFactory
from sources import conf
from sources import fileops
from sources.models import FileOperation
from sources.testing.cloud import Cloud

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from documents.models import Document
    from paperless_testing.dirs import PaperlessDirs

Status = FileOperation.Status
CHANGES = "/api/sources/file-changes/"


@pytest.fixture
def client(admin_user) -> APIClient:
    client = APIClient()
    client.force_authenticate(admin_user)
    return client


def url(document: Document) -> str:
    return f"/api/sources/documents/{document.pk}/"


def retry_url(document: Document) -> str:
    return f"{url(document)}file-operation/retry/"


class TestSettings:
    def test_beat_schedule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from paperless.settings import sources as mod

        monkeypatch.setattr(mod, "SOURCES_ENABLED", True)
        monkeypatch.setattr(mod, "SOURCES_UPLOAD_CRON", "*/7 * * * *")
        (entry,) = mod.parse_sources_beat_schedule("disable").values()
        assert entry["task"] == "sources.tasks.process_file_operations"
        monkeypatch.setattr(mod, "SOURCES_UPLOAD_CRON", "disable")
        assert mod.parse_sources_beat_schedule("disable") == {}
        monkeypatch.setattr(mod, "SOURCES_UPLOAD_CRON", "*/7 * * * *")
        monkeypatch.setattr(mod, "SOURCES_ENABLED", False)
        assert mod.parse_sources_beat_schedule("disable") == {}

    @pytest.mark.parametrize(("value", "expected"), [(7, 7), (0, 0), (-3, 0)])
    def test_limit(
        self,
        settings: SettingsWrapper,
        value: int,
        expected: int,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = value
        assert conf.confirm_file_changes_above() == expected


class TestDocument:
    def test_without_operation(self, cloud: Cloud, client: APIClient) -> None:
        assert client.get(url(DocumentFactory())).data["file_operation"] is None
        document = cloud.indexed("/a.pdf")
        assert client.get(url(document)).data["file_operation"] is None
        response = client.post(retry_url(document))
        assert response.status_code == 409
        assert response.data["code"] == "no_file_operation"

    def test_planned_and_done(self, cloud: Cloud, client: APIClient) -> None:
        cloud.backend.create("/b.pdf", b"other")
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        state = client.get(url(document)).data["file_operation"]
        assert state == {
            "status": "collected",
            "kind": "move",
            "cause": "change",
            "target": "/business/b.pdf",
            "drive": cloud.drive.pk,
            "drive_name": "Business",
            "error": "",
            "attempts": 0,
            "finished_at": None,
            "can_retry": False,
        }
        cloud.work()
        state = client.get(url(document)).data["file_operation"]
        assert state["status"] == "done"
        assert state["target"] == "/business/b (PPL-1).pdf"
        assert state["finished_at"]

    def test_refused_and_retried(self, cloud: Cloud, client: APIClient) -> None:
        cloud.set_mode("upload_only")
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        state = client.get(url(document)).data["file_operation"]
        assert (state["status"], state["can_retry"]) == ("refused", True)
        assert "mode" in state["error"]
        # Still not allowed
        assert client.post(retry_url(document)).data["status"] == "refused"
        cloud.set_mode("move_rename")
        assert client.post(retry_url(document)).data["status"] == "collected"
        cloud.work()
        assert cloud.paths == ["/b.pdf"]

    def test_nothing_left_to_do(self, cloud: Cloud, client: APIClient) -> None:
        """The user renamed the file by hand meanwhile."""
        cloud.set_mode("upload_only")
        document = cloud.indexed("/a.pdf")
        cloud.change(document, title="b")
        cloud.backend.move("/a.pdf", "/b.pdf")
        cloud.sync()
        response = client.post(retry_url(document))
        assert response.status_code == 204

    def test_errors(
        self,
        cloud: Cloud,
        client: APIClient,
        settings: SettingsWrapper,
    ) -> None:
        document = cloud.indexed("/a.pdf")
        settings.SOURCES_ENABLED = False
        assert client.post(retry_url(document)).data["code"] == "disabled"
        missing = "/api/sources/documents/999999/file-operation/retry/"
        assert client.post(missing).status_code == 404

    def test_needs_the_right_to_change(
        self,
        cloud: Cloud,
        django_user_model,
    ) -> None:
        user = django_user_model.objects.create_user("viewer")
        user.user_permissions.add(Permission.objects.get(codename="view_document"))
        other = django_user_model.objects.create_user("other")
        nobody = django_user_model.objects.create_user("nobody")
        document = cloud.indexed("/a.pdf", owner=user)
        client = APIClient()
        client.force_authenticate(user)
        assert client.post(retry_url(document)).status_code == 403
        foreign = DocumentFactory(owner=other)
        assert client.post(retry_url(foreign)).status_code == 404
        client.force_authenticate(nobody)
        assert client.post(retry_url(document)).status_code == 403


class TestFileChanges:
    @pytest.fixture
    def waiting(self, cloud: Cloud, settings: SettingsWrapper) -> list[Document]:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 2
        cloud.indexed("/New/twin.pdf", b"bb")
        documents = [
            cloud.indexed(f"/{name}.pdf", name.encode() * number)
            for number, name in enumerate("abc", 1)
        ]
        path = cloud.storage_path("New/{{ title }}")
        for document in documents:
            cloud.change(document, storage_path=path)
        cloud.work()
        return documents

    def test_list_and_summary(
        self,
        cloud: Cloud,
        client: APIClient,
        waiting: list[Document],
    ) -> None:
        data = client.get(CHANGES).data
        assert data["count"] == 3
        assert data["results"][1] == {
            "document": waiting[1].pk,
            "title": "b",
            "kind": "move",
            "cause": "change",
            "status": "confirm",
            "drive": cloud.drive.pk,
            "drive_name": "Business",
            "old_drive_name": "Business",
            "old_path": "/b.pdf",
            "new_path": "/New/b.pdf",
            "identical_file": "/New/twin.pdf",
        }
        assert data["results"][0]["identical_file"] is None
        assert client.get(f"{CHANGES}summary/").data == {
            "waiting": 3,
            "collected": 0,
            "merges": 1,
            "limit": 2,
        }
        assert len(client.get(f"{CHANGES}?page_size=2").data["results"]) == 2

    def test_other_sources(
        self,
        cloud: Cloud,
        client: APIClient,
        settings: SettingsWrapper,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        other = Cloud(cloud.capture, "Private")
        for name, storage_path in (
            ("a", other.storage_path("New/{{ title }}")),
            ("b", cloud.storage_path("Own/{{ title }}", "paperless")),
        ):
            document = cloud.indexed(f"/{name}.pdf", name.encode())
            cloud.change(document, storage_path=storage_path)
        stored = cloud.stored(paperless_dirs.originals_dir / "c.pdf", title="c")
        cloud.change(stored, storage_path=other.storage_path("Up/{{ title }}"))
        cloud.work()
        changes = {row["title"]: row for row in client.get(CHANGES).data["results"]}
        assert {
            title: (row["kind"], row["old_drive_name"], row["drive_name"])
            for title, row in changes.items()
        } == {
            "a": ("transfer", "Business", "Private"),
            "b": ("store", "Business", "Business"),
            "c": ("upload", None, "Private"),
        }
        assert changes["b"]["new_path"] == "/Own/b.pdf"
        response = client.get(f"/api/sources/documents/{changes['b']['document']}/")
        assert response.data["file_operation"]["target"] == "/Own/b.pdf"

    def test_decisions(
        self,
        cloud: Cloud,
        client: APIClient,
        waiting: list[Document],
    ) -> None:
        first, _second, third = waiting
        response = client.post(
            f"{CHANGES}reject/",
            {"documents": [first.pk]},
            format="json",
        )
        assert response.data == {"count": 1}
        response = client.post(
            f"{CHANGES}confirm/",
            {"documents": [third.pk, first.pk]},
            format="json",
        )
        assert response.data == {"count": 1}
        cloud.work()
        assert cloud.paths == ["/New/c.pdf", "/New/twin.pdf", "/a.pdf", "/b.pdf"]
        response = client.post(f"{CHANGES}confirm/", {"all": True}, format="json")
        assert response.data == {"count": 1}
        cloud.work()
        assert cloud.paths == ["/New/c.pdf", "/New/twin.pdf", "/a.pdf"]
        assert client.get(f"{CHANGES}summary/").data["waiting"] == 0

    @pytest.mark.parametrize(
        "body",
        [{}, {"all": False}, {"documents": []}, {"documents": [1], "all": True}],
    )
    def test_needs_a_selection(
        self,
        client: APIClient,
        waiting: list[Document],
        body: dict,
    ) -> None:
        for decision in ("confirm", "reject"):
            response = client.post(f"{CHANGES}{decision}/", body, format="json")
            assert response.status_code == 400
        assert fileops.to_confirm().count() == 3

    def test_admins_only(self, cloud: Cloud, regular_user) -> None:
        client = APIClient()
        client.force_authenticate(regular_user)
        assert client.get(CHANGES).status_code == 403
        assert client.get(f"{CHANGES}summary/").status_code == 403
        for decision in ("confirm", "reject"):
            response = client.post(f"{CHANGES}{decision}/", {"all": True})
            assert response.status_code == 403
