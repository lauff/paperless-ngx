"""Moving existing documents to their storage path (#195)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import Permission
from guardian.shortcuts import assign_perm
from rest_framework.test import APIClient

from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import TagFactory
from sources import sorting
from sources.models import FileOperation
from sources.models import PathRule
from sources.services import add_rule

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from documents.models import Document
    from paperless_testing.dirs import PaperlessDirs
    from sources.testing.cloud import Cloud

API = "/api/sources"
MOVES = f"{API}/storage-moves/"
PREVIEW = f"{MOVES}preview/"
Status = FileOperation.Status


@pytest.fixture
def client(admin_user) -> APIClient:
    return client_of(admin_user)


def client_of(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user)
    return client


def select(*documents: Document) -> dict:
    return {"documents": [document.pk for document in documents]}


def preview(client: APIClient, *documents: Document) -> dict:
    response = client.post(PREVIEW, select(*documents), format="json")
    assert response.status_code == 200, response.data
    return response.data


def move(cloud: Cloud, client: APIClient, *documents: Document) -> dict:
    with cloud.capture(execute=True):
        response = client.post(MOVES, select(*documents), format="json")
    assert response.status_code == 200, response.data
    cloud.work()
    return response.data


def sorted_later(cloud: Cloud, path: str, content: bytes, storage_path, **kwargs):
    """Indexed with a storage path before its source could move files."""
    return cloud.indexed(path, content, storage_path=storage_path, **kwargs)


class TestMoving:
    def test_existing_documents(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("Bills/{{ title }}", "current")
        first = sorted_later(cloud, "/a.pdf", b"a", storage_path)
        second = sorted_later(cloud, "/Bills/b.pdf", b"b", storage_path)
        cloud.work()
        assert cloud.paths == ["/Bills/b.pdf", "/a.pdf"]  # nothing by itself

        plan = preview(client, first, second)
        assert plan["in_place"] == 1
        assert plan["refused"] == []
        assert plan["needs_confirmation"] is False
        assert plan["moves"] == [
            {
                "document": first.pk,
                "title": "a",
                "kind": "move",
                "drive_name": "Business",
                "old_drive_name": "Business",
                "old_path": "/a.pdf",
                "new_path": "/Bills/a.pdf",
                "waiting": False,
                "identical_file": None,
            },
        ]
        assert cloud.paths == ["/Bills/b.pdf", "/a.pdf"]
        assert cloud.operation(first).status == Status.IDLE

        result = move(cloud, client, first, second)
        assert result == {"count": 1, "needs_confirmation": False}
        assert cloud.paths == ["/Bills/a.pdf", "/Bills/b.pdf"]
        assert preview(client, first, second)["in_place"] == 2

    def test_document_without_a_recorded_target(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        storage_path = cloud.storage_path("Bills/{{ title }}", "current")
        document = cloud.indexed("/a.pdf", storage_path=storage_path, baseline=False)
        FileOperation.objects.all().delete()
        assert len(preview(client, document)["moves"]) == 1
        assert not FileOperation.objects.exists()
        move(cloud, client, document)
        assert cloud.paths == ["/Bills/a.pdf"]

    def test_moved_by_hand_out_of_its_folder(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, storage_path=cloud.storage_path("B/{{ title }}"))
        cloud.work()
        cloud.backend.move("/B/a.pdf", "/Desk/a.pdf")
        cloud.sync()
        assert cloud.paths == ["/Desk/a.pdf"]
        move(cloud, client, document)
        assert cloud.paths == ["/B/a.pdf"]

    def test_stored_document_goes_into_its_source(
        self,
        cloud: Cloud,
        client: APIClient,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        document = cloud.stored(paperless_dirs.originals_dir / "1.pdf", title="a")
        cloud.change(document, storage_path=cloud.storage_path("B/{{ title }}"))
        FileOperation.objects.update(base_path="?", status=Status.IDLE)
        cloud.work()
        assert cloud.paths == []  # from before the update
        [planned] = preview(client, document)["moves"]
        assert (planned["kind"], planned["old_path"]) == ("upload", "")
        assert planned["new_path"] == "/B/a.pdf"
        move(cloud, client, document)
        assert cloud.paths == ["/B/a.pdf"]

    def test_into_paperless(
        self,
        cloud: Cloud,
        client: APIClient,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "paperless")
        document = sorted_later(cloud, "/a.pdf", b"a", storage_path)
        [planned] = preview(client, document)["moves"]
        assert (planned["kind"], planned["drive_name"]) == ("store", None)
        move(cloud, client, document)
        document.refresh_from_db()
        assert f"/{document.filename}" == planned["new_path"]
        assert cloud.paths == []

    def test_inbox_tag_waits(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("Bills/{{ title }}", "current")
        document = sorted_later(cloud, "/a.pdf", b"a", storage_path)
        tag = TagFactory(is_inbox_tag=True)
        document.tags.add(tag)
        assert preview(client, document)["moves"][0]["waiting"] is True
        assert move(cloud, client, document)["count"] == 1
        assert cloud.paths == ["/a.pdf"]
        cloud.remove_tag(document, tag)
        cloud.work()
        assert cloud.paths == ["/Bills/a.pdf"]

    def test_planned_already(self, cloud: Cloud, client: APIClient) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.change(document, storage_path=cloud.storage_path("B/{{ title }}"))
        before = cloud.operation(document)
        assert before.status == Status.COLLECTED
        with cloud.capture(execute=True):
            client.post(MOVES, select(document), format="json")
        assert cloud.operation(document).collected_at == before.collected_at
        cloud.work()
        assert cloud.paths == ["/B/a.pdf"]


class TestStaying:
    def test_reasons(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("Private/{{ title }}", "current")
        add_rule(cloud.drive, kind=PathRule.Kind.EXCLUDE, expression="/Private/**")
        excluded = sorted_later(cloud, "/a.pdf", b"a", storage_path)
        plain = cloud.indexed("/b.pdf", b"b")
        busy = sorted_later(cloud, "/c.pdf", b"c", storage_path)
        FileOperation.objects.filter(document=busy).update(status=Status.RUNNING)
        plan = preview(client, excluded, plain, busy)
        assert plan["moves"] == []
        reasons = {row["document"]: row["reason"] for row in plan["refused"]}
        assert "excluded by the path rules" in reasons[excluded.pk]
        assert reasons[plain.pk] == sorting.NO_STORAGE_PATH
        assert reasons[busy.pk] == sorting.BUSY

    def test_mode(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        document = sorted_later(cloud, "/a.pdf", b"a", storage_path)
        cloud.set_mode("read_only")
        [row] = preview(client, document)["refused"]
        assert row["path"] == "/a.pdf"
        assert "does not allow moving" in row["reason"]
        assert move(cloud, client, document)["count"] == 0
        assert cloud.operation(document).status == Status.IDLE
        assert cloud.paths == ["/a.pdf"]

    def test_file_is_gone(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        document = DocumentFactory(filename=None, storage_path=storage_path)
        [row] = preview(client, document)["refused"]
        assert "not available" in row["reason"]

    def test_only_documents_the_user_may_change(
        self,
        cloud: Cloud,
        django_user_model,
        admin_user,
    ) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        documents = [
            sorted_later(cloud, f"/{n}.pdf", n.encode(), storage_path, owner=admin_user)
            for n in "abc"
        ]
        changeable, visible, hidden = documents
        user = django_user_model.objects.create_user("editor")
        client = client_of(user)
        response = client.post(PREVIEW, select(changeable), format="json")
        assert response.status_code == 403
        user.user_permissions.set(
            Permission.objects.filter(
                codename__in=["view_document", "change_document"],
            ),
        )
        user = django_user_model.objects.get(pk=user.pk)
        client = client_of(user)
        for document in (changeable, visible):
            assign_perm("view_document", user, document)
        assign_perm("change_document", user, changeable)
        plan = preview(client, *documents)
        assert [row["document"] for row in plan["moves"]] == [changeable.pk]
        assert [(row["document"], row["reason"]) for row in plan["refused"]] == [
            (visible.pk, sorting.NO_PERMISSION),
        ]
        assert move(cloud, client, *documents)["count"] == 1
        assert cloud.paths == ["/B/a.pdf", "/b.pdf", "/c.pdf"]
        assert not hidden.source_locations.filter(path__startswith="/B").exists()


class TestIdenticalFiles:
    """The preview says which files end up merged, as it happens then."""

    def test_as_previewed(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        there = cloud.indexed("/B/there.pdf", b"same")
        first = sorted_later(cloud, "/1.pdf", b"same", storage_path)
        second = sorted_later(cloud, "/2.pdf", b"both", storage_path)
        third = sorted_later(cloud, "/3.pdf", b"both", storage_path)
        plan = preview(client, first, second, third)
        identical = {row["document"]: row["identical_file"] for row in plan["moves"]}
        assert identical == {
            first.pk: "/B/there.pdf",
            second.pk: None,
            third.pk: "/B/2.pdf",
        }
        move(cloud, client, first, second, third)
        assert cloud.paths == ["/B/2.pdf", "/B/there.pdf"]
        there.refresh_from_db()
        for merged in (first, third):
            merged.refresh_from_db()
            assert merged.deleted_at is not None

    def test_twin_moves_away_first(self, cloud: Cloud, client: APIClient) -> None:
        away = cloud.storage_path("C/{{ title }}", "current")
        here = cloud.storage_path("B/{{ title }}", "current")
        first = sorted_later(cloud, "/B/1.pdf", b"same", away)
        second = sorted_later(cloud, "/2.pdf", b"same", here)
        plan = preview(client, first, second)
        assert [row["identical_file"] for row in plan["moves"]] == [None, None]
        move(cloud, client, first, second)
        assert cloud.paths == ["/B/2.pdf", "/C/1.pdf"]

    def test_other_owner(
        self,
        cloud: Cloud,
        client: APIClient,
        admin_user,
    ) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        cloud.indexed("/B/there.pdf", b"same", owner=admin_user)
        document = sorted_later(cloud, "/1.pdf", b"same", storage_path)
        [row] = preview(client, document)["moves"]
        assert row["identical_file"] is None
        move(cloud, client, document)
        assert cloud.paths == ["/B/1.pdf", "/B/there.pdf"]


class TestLimits:
    def test_large_change_waits(
        self,
        cloud: Cloud,
        client: APIClient,
        settings: SettingsWrapper,
    ) -> None:
        settings.SOURCES_CONFIRM_FILE_CHANGES_ABOVE = 1
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        documents = [
            sorted_later(cloud, f"/{n}.pdf", n.encode(), storage_path) for n in "ab"
        ]
        assert preview(client, *documents)["needs_confirmation"] is True
        assert move(cloud, client, *documents) == {
            "count": 2,
            "needs_confirmation": True,
        }
        assert cloud.paths == ["/a.pdf", "/b.pdf"]
        assert client.get(f"{API}/file-changes/").data["count"] == 2
        client.post(f"{API}/file-changes/confirm/", {"all": True}, format="json")
        cloud.work()
        assert cloud.paths == ["/B/a.pdf", "/B/b.pdf"]

    def test_too_many(
        self,
        cloud: Cloud,
        client: APIClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sorting, "MAX_DOCUMENTS", 1)
        documents = [cloud.indexed("/a.pdf", b"a"), cloud.indexed("/b.pdf", b"b")]
        response = client.post(PREVIEW, select(*documents), format="json")
        assert response.status_code == 400
        assert "at most 1" in str(response.data["documents"])

    def test_selection_by_filter(self, cloud: Cloud, client: APIClient) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        first = sorted_later(cloud, "/a.pdf", b"a", storage_path)
        second = sorted_later(cloud, "/b.pdf", b"b", storage_path)
        other = cloud.indexed("/c.pdf", b"c")
        response = client.post(
            PREVIEW,
            {
                "all": True,
                "filters": {"storage_path__id__in": str(storage_path.pk)},
                "excluded_documents": [second.pk],
            },
            format="json",
        )
        assert [row["document"] for row in response.data["moves"]] == [first.pk]
        assert response.data["refused"] == []
        assert other.pk not in {row["document"] for row in response.data["moves"]}

    def test_switched_off(
        self,
        cloud: Cloud,
        client: APIClient,
        settings: SettingsWrapper,
    ) -> None:
        document = cloud.indexed("/a.pdf")
        settings.SOURCES_ENABLED = False
        response = client.post(MOVES, select(document), format="json")
        assert response.status_code == 409
        assert response.data["code"] == "disabled"

    def test_queries_do_not_grow_with_the_sources(
        self,
        cloud: Cloud,
        client: APIClient,
        django_assert_max_num_queries,
    ) -> None:
        storage_path = cloud.storage_path("B/{{ title }}", "current")
        documents = [
            sorted_later(cloud, f"/{n}.pdf", b"%d" % n, storage_path) for n in range(20)
        ]
        with django_assert_max_num_queries(20 * 8 + 25):
            assert len(preview(client, *documents)["moves"]) == 20

    def test_offered_only_if_it_has_an_effect(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        def offered() -> bool:
            url = f"{API}/documents/indexed/"
            response = client.post(url, {"documents": []}, format="json")
            return response.data["can_move_files"]

        assert offered()
        cloud.set_mode("read_only")
        assert not offered()
        cloud.set_mode("upload_only")
        cloud.storage_path("B/{{ title }}")
        assert offered()
