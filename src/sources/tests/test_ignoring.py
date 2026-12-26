"""Ignoring the files of many documents at once (#216).

The most important promise: no file is ever deleted by it, in no mode of the
source, neither now nor when the trash is emptied later.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from rest_framework.test import APIClient

from documents.models import Document
from documents.models import Note
from documents.tasks import empty_trash
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import TagFactory
from sources import ignoring
from sources import services
from sources import sync
from sources import tasks
from sources.indexer import IndexingHandler
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import PendingItem
from sources.models import PhotoCheckExemption
from sources.models import SourceDrive

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from sources.testing.cloud import Cloud

API = "/api/sources/ignore-files/"
PREVIEW = f"{API}preview/"
Mode = SourceDrive.Mode


@pytest.fixture(autouse=True)
def _tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Syncs are run by the tests; ignoring runs right away."""
    monkeypatch.setattr(tasks.sync_drive, "apply_async", mock.Mock())
    monkeypatch.setattr(tasks.ignore_files, "delay", tasks.ignore_files)


@pytest.fixture
def client(admin_user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(admin_user)
    return client


@pytest.fixture
def post(
    client: APIClient,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> Callable[..., Any]:
    def call(url: str, client: APIClient = client, **data: Any):
        with django_capture_on_commit_callbacks(execute=True):
            return client.post(url, data, format="json")

    return call


def location_of(document: Document) -> DocumentLocation:
    return DocumentLocation.global_objects.get(document_id=document.pk)


def in_trash(document: Document) -> bool:
    return Document.global_objects.get(pk=document.pk).deleted_at is not None


class TestNoFileIsDeleted:
    @pytest.mark.parametrize("mode", Mode.values)
    def test_not_by_ignoring_and_not_by_emptying_the_trash(
        self,
        cloud: Cloud,
        mode: str,
    ) -> None:
        cloud.set_mode(mode)
        documents = [cloud.indexed(f"/{n}.jpg", b"%d" % n) for n in range(3)]
        paths = cloud.paths

        with cloud.capture(execute=True):
            assert ignoring.ignore([d.pk for d in documents]) == 3
        cloud.work()
        cloud.sync()
        assert all(in_trash(d) for d in documents)
        assert not DeletedFile.objects.exists()
        assert cloud.paths == paths

        with cloud.capture(execute=True):
            empty_trash(doc_ids=[d.pk for d in documents])
        cloud.work()
        cloud.sync()
        assert not Document.global_objects.exists()
        assert cloud.paths == paths
        # and they stay ignored
        assert IgnoredItem.objects.filter(reason="manual").count() == 3
        assert not PendingItem.objects.exists()

    def test_not_after_restoring_and_ignoring_again(self, cloud: Cloud) -> None:
        cloud.set_mode(Mode.MOVE_RENAME_DELETE)
        document = cloud.indexed("/a.jpg")
        for _ in range(2):
            with cloud.capture(execute=True):
                assert ignoring.ignore([document.pk]) == 1
            with cloud.capture(execute=True):
                Document.global_objects.get(pk=document.pk).restore(strict=False)
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        cloud.work()
        assert cloud.paths == ["/a.jpg"]

    def test_even_if_the_user_deletes_documents_in_the_same_call(
        self,
        cloud: Cloud,
    ) -> None:
        """Inside a function that deletes files, ignoring still does not."""
        from sources.on_purpose import deletes_files

        cloud.set_mode(Mode.MOVE_RENAME_DELETE)
        document = cloud.indexed("/a.jpg")
        with cloud.capture(execute=True):
            deletes_files(ignoring.ignore)([document.pk])
        cloud.work()
        assert cloud.paths == ["/a.jpg"]
        assert not DeletedFile.objects.exists()

    def test_deleting_still_deletes(self, cloud: Cloud) -> None:
        """The counterpart: shows that these tests would notice it."""
        cloud.set_mode(Mode.MOVE_RENAME_DELETE)
        cloud.delete(cloud.indexed("/a.jpg"))
        cloud.work()
        assert cloud.paths == []


class TestIgnore:
    def test_leaves_the_index_at_once(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        other = cloud.indexed("/b.jpg", b"other")
        with cloud.capture(execute=True):
            assert ignoring.ignore([document.pk]) == 1
        assert in_trash(document)
        assert not in_trash(other)
        assert location_of(document).status == "deleted"
        item = IgnoredItem.objects.get()
        assert (item.path, item.reason) == ("/a.jpg", "manual")
        assert item.external_id == location_of(document).external_id
        # Without a full listing
        assert not sync.full_resync_requested(cloud.drive)

    def test_works_in_batches(
        self,
        cloud: Cloud,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(ignoring, "BATCH_SIZE", 2)
        documents = [cloud.indexed(f"/{n}.jpg", b"%d" % n) for n in range(5)]
        with cloud.capture(execute=True):
            assert ignoring.ignore([d.pk for d in documents]) == 5
            assert ignoring.ignore([d.pk for d in documents]) == 0
        assert IgnoredItem.objects.count() == 5

    def test_a_failed_batch_changes_nothing(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        with (
            mock.patch("documents.bulk_edit.delete", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            ignoring.ignore([document.pk])
        assert not in_trash(document)
        assert location_of(document).status == "present"
        assert not IgnoredItem.objects.exists()

    def test_ignored_already_but_not_synced_yet(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        IgnoredItem.objects.create(
            drive=cloud.drive,
            external_id=location_of(document).external_id,
            path="/a.jpg",
        )
        with cloud.capture(execute=True):
            assert ignoring.ignore([document.pk]) == 1
        assert in_trash(document)

    def test_versions_go_too_and_queued_ones_are_forgotten(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        version = DocumentFactory(root_document=document, filename=None)
        cloud.backend.modify("/a.jpg", b"new")
        cloud.sync()
        PendingItem.objects.filter(kind="modified").update(status="pending")
        with cloud.capture(execute=True):
            assert ignoring.ignore([document.pk]) == 1
        assert in_trash(version)
        assert not PendingItem.objects.exists()

    def test_originals_in_paperless_and_busy_files_are_left_alone(
        self,
        cloud: Cloud,
    ) -> None:
        stored = DocumentFactory()
        moving = cloud.indexed("/moving.jpg", b"1")
        reading = cloud.indexed("/reading.jpg", b"2")
        FileOperation.objects.update_or_create(
            document=moving,
            defaults={"status": "running"},
        )
        PendingItem.objects.create(
            drive=cloud.drive,
            key="x",
            path="/reading.jpg",
            kind="modified",
            document_id=reading.pk,
            status="processing",
        )
        ids = [stored.pk, moving.pk, reading.pk]
        plan = ignoring.plan(ids, deletable=ids)
        assert plan == ignoring.Plan(documents=[], not_in_source=1, busy=2)
        assert ignoring.ignore(ids) == 0
        assert not any(in_trash(d) for d in (stored, moving, reading))
        assert not IgnoredItem.objects.exists()


class TestSync:
    def test_run_that_began_before_does_not_bring_it_back(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        for changed in (False, True):
            handler = IndexingHandler(cloud.drive)
            if not changed:
                with cloud.capture(execute=True):
                    ignoring.ignore([document.pk])
            else:
                cloud.backend.modify("/a.jpg", b"new")
            batch = cloud.drive.get_adapter().changes(None)
            assert [handler.handle(event) for event in batch.events] == ["ignored"]
            assert in_trash(document)
        assert not PendingItem.objects.exists()

    def test_full_listing(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        sync.request_full_resync(cloud.drive)
        assert cloud.sync().counts.get("ignored") == 1
        assert in_trash(document)

    def test_copy_elsewhere_is_a_file_of_its_own(
        self,
        cloud: Cloud,
        cloud_adapter: Any,
    ) -> None:
        """It must not bring the ignored document back from the trash."""
        document = cloud.indexed("/a.jpg", b"same")
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        cloud.backend.create("/copy/a.jpg", b"same")
        cloud.sync()
        handler = IndexingHandler(cloud.drive, dispatch=mock.Mock())
        handler.consume_pending(PendingItem.objects.get())
        handler.dispatch.assert_called_once()
        assert in_trash(document)
        assert IgnoredItem.objects.count() == 1


class TestBringingBack:
    def test_restored_document_has_its_file_again(self, cloud: Cloud) -> None:
        documents = [cloud.indexed(f"/{n}.jpg", b"%d" % n) for n in range(3)]
        tag = TagFactory()
        documents[0].tags.add(tag)
        Note.objects.create(document=documents[0], note="mine")
        with cloud.capture(execute=True):
            ignoring.ignore([d.pk for d in documents])
        with mock.patch.object(services, "queue_sync") as queue:
            for document in documents:
                Document.global_objects.get(pk=document.pk).restore(strict=False)
        queue.assert_called_once()  # not one for every document
        assert not IgnoredItem.objects.exists()
        # images: never taken for photos again
        assert PhotoCheckExemption.objects.count() == 3
        for document in documents:
            location = location_of(document)
            assert (location.status, location.gone_at) == ("present", None)
            assert location.deleted_at is None
        cloud.sync()
        restored = Document.objects.get(pk=documents[0].pk)
        assert list(restored.tags.all()) == [tag]
        assert restored.notes.count() == 1
        assert Document.objects.count() == 3

    def test_file_that_is_gone_meanwhile(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        cloud.backend.delete("/a.jpg")
        cloud.sync()
        with cloud.capture(execute=True):
            Document.global_objects.get(pk=document.pk).restore(strict=False)
        cloud.sync()
        assert in_trash(document)

    def test_reincluded_file_gets_its_document_back(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        document.tags.add(tag := TagFactory())
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        with cloud.capture(execute=True):
            services.reinclude(IgnoredItem.objects.get())
            services.rules_changed(cloud.drive)
        cloud.sync()
        assert list(Document.objects.get(pk=document.pk).tags.all()) == [tag]
        assert location_of(document).status == "present"

    def test_reincluded_after_the_trash_was_emptied(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.jpg")
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        with cloud.capture(execute=True):
            empty_trash(doc_ids=[document.pk])
        with cloud.capture(execute=True):
            services.reinclude(IgnoredItem.objects.get())
            services.rules_changed(cloud.drive)
        cloud.sync()
        assert PendingItem.objects.get().kind == "new"

    def test_other_documents_from_the_trash(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        cloud.set_mode(Mode.READ_ONLY)
        cloud.delete(document)
        with mock.patch.object(services, "queue_sync") as queue:
            Document.global_objects.get(pk=document.pk).restore(strict=False)
        queue.assert_not_called()

    def test_other_files_get_no_photo_exemption(self, cloud: Cloud) -> None:
        document = cloud.indexed("/a.pdf")
        with cloud.capture(execute=True):
            ignoring.ignore([document.pk])
        services.reinclude(IgnoredItem.objects.get())
        assert not PhotoCheckExemption.objects.exists()


class TestApi:
    def test_preview_and_ignore(self, cloud: Cloud, post, settings) -> None:
        settings.EMPTY_TRASH_DELAY = 14
        cloud.set_mode(Mode.MOVE_RENAME_DELETE)
        documents = [cloud.indexed(f"/{n}.jpg", b"%d" % n) for n in range(2)]
        stored = DocumentFactory()
        ids = [d.pk for d in (*documents, stored)]
        response = post(PREVIEW, documents=ids)
        assert response.status_code == 200
        assert response.data == {
            "documents": [d.pk for d in documents],
            "not_in_source": 1,
            "busy": 0,
            "not_permitted": 0,
            "trash_days": 14,
        }
        assert not any(in_trash(d) for d in documents)
        assert post(API, documents=ids).data == {"count": 2}
        assert all(in_trash(d) for d in documents)
        assert not in_trash(stored)
        cloud.work()
        assert cloud.paths == ["/0.jpg", "/1.jpg"]

    def test_selection_by_filter(self, cloud: Cloud, post) -> None:
        photo = cloud.indexed("/a.jpg", b"1", title="Beach")
        bill = cloud.indexed("/b.jpg", b"2", title="Bill")
        kept = cloud.indexed("/c.jpg", b"3", title="Beach party")
        data = {
            "all": True,
            "filters": {"title__icontains": "beach"},
            "excluded_documents": [kept.pk],
        }
        assert post(API, **data).data == {"count": 1}
        assert [in_trash(d) for d in (photo, bill, kept)] == [True, False, False]

    def test_nothing_to_ignore(self, cloud: Cloud, post) -> None:
        with mock.patch("sources.views.ignore_files.delay") as delay:
            assert post(API, documents=[DocumentFactory().pk]).data == {"count": 0}
        delay.assert_not_called()

    def test_not_while_documents_are_split(self, cloud: Cloud, post) -> None:
        with mock.patch("sources.splitting.in_the_way", return_value=True):
            response = post(API, documents=[cloud.indexed("/a.jpg").pk])
        assert response.status_code == 409

    def test_permissions(self, cloud: Cloud, post) -> None:
        user = User.objects.create_user("user")
        client = APIClient()
        client.force_authenticate(user)
        own = cloud.indexed("/own.jpg", b"1", owner=user)
        free = cloud.indexed("/free.jpg", b"2", owner=None)
        shared = cloud.indexed(
            "/shared.jpg",
            b"3",
            owner=User.objects.create(username="x"),
        )
        from guardian.shortcuts import assign_perm

        assign_perm("view_document", user, shared)
        assign_perm("change_document", user, shared)
        ids = [own.pk, free.pk, shared.pk]

        def grant(name: str) -> None:
            user.user_permissions.add(Permission.objects.get(codename=name))
            client.force_authenticate(User.objects.get(pk=user.pk))

        grant("view_document")
        grant("change_document")
        for url in (PREVIEW, API):
            assert post(url, client, documents=ids).status_code == 403
        grant("delete_document")
        data = post(PREVIEW, client, documents=ids).data
        assert (data["documents"], data["not_permitted"]) == ([own.pk, free.pk], 1)
        assert post(API, client, documents=ids).data == {"count": 2}
        assert [in_trash(d) for d in (own, free, shared)] == [True, True, False]

        user.user_permissions.remove(
            Permission.objects.get(codename="change_document"),
        )
        client.force_authenticate(User.objects.get(pk=user.pk))
        other = cloud.indexed("/other.jpg", b"4", owner=user)
        assert post(PREVIEW, client, documents=[other.pk]).data["documents"] == []

    def test_anonymous(self, db: None) -> None:
        assert APIClient().post(API, {"documents": [1]}).status_code in (401, 403)

    def test_menu_entry_needs_a_source(self, client: APIClient, db: None) -> None:
        url = "/api/sources/documents/indexed/"
        data = {"documents": []}
        assert client.post(url, data, format="json").data["can_ignore_files"] is False

    def test_menu_entry(self, client: APIClient, cloud: Cloud) -> None:
        url = "/api/sources/documents/indexed/"
        data = {"documents": []}
        assert client.post(url, data, format="json").data["can_ignore_files"] is True
