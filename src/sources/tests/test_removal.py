"""Removing a source together with its documents (#163)."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.contrib.auth.models import Permission
from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone
from guardian.shortcuts import assign_perm

from documents import bulk_edit
from documents.models import Document
from documents.tasks import empty_trash
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import removal
from sources import tasks
from sources.consumer import IndexOnlyError
from sources.consumer import LocationSpec
from sources.consumer import index_only_plugins
from sources.duplicates import find_duplicate
from sources.duplicates import store_location
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PendingItem
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.sync import SyncRunner
from sources.sync import lock_for
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_env")]

API = "/api/sources"
Status = DocumentLocation.Status


@pytest.fixture
def index() -> mock.MagicMock:
    return mock.MagicMock()


@pytest.fixture
def _env(settings: Settings, tmp_path: Path, index: mock.MagicMock):
    settings.DATA_DIR = tmp_path / "data"
    settings.SOURCES_ENABLED = True
    with (
        mock.patch("documents.search.get_backend", return_value=index),
        mock.patch("documents.bulk_edit.DocumentsStatusManager"),
    ):
        yield


@pytest.fixture
def drive() -> SourceDrive:
    return SourceDriveFactory(name="Main")


@pytest.fixture
def queued():
    """Capture the background tasks instead of reaching a broker."""
    with (
        mock.patch("sources.tasks.remove_drive.delay") as remove_drive,
        mock.patch("sources.tasks.remove_account.delay") as remove_account,
    ):
        yield mock.Mock(drive=remove_drive, account=remove_account)


def in_drive(drive: SourceDrive, **document: Any) -> Document:
    document.setdefault("filename", None)
    doc = DocumentFactory(**document)
    DocumentLocationFactory(drive=drive, document=doc)
    return doc


def alive(document: Document) -> bool:
    return Document.objects.filter(pk=document.pk).exists()


def trashed(document: Document) -> bool:
    return Document.deleted_objects.filter(pk=document.pk).exists()


def mark(obj: SourceDrive | SourceAccount) -> None:
    now = timezone.now()
    type(obj).objects.filter(pk=obj.pk).update(removal_requested_at=now)
    drives = (
        SourceDrive.objects.filter(pk=obj.pk)
        if isinstance(obj, SourceDrive)
        else obj.drives
    )
    drives.update(removal_requested_at=now, active=False)


class TestExclusiveDocuments:
    def ids(self, *drives: SourceDrive) -> set[int]:
        documents = removal.exclusive_documents([d.pk for d in drives])
        return set(documents.values_list("pk", flat=True))

    def test_only_documents_of_the_drive(self, drive: SourceDrive) -> None:
        mine = in_drive(drive)
        in_drive(SourceDriveFactory())
        DocumentFactory()
        assert self.ids(drive) == {mine.pk}

    def test_two_copies_in_the_same_drive(self, drive: SourceDrive) -> None:
        doc = in_drive(drive)
        DocumentLocationFactory(drive=drive, document=doc)
        assert self.ids(drive) == {doc.pk}
        assert removal.exclusive_documents([drive.pk]).count() == 1

    @pytest.mark.parametrize(
        ("other_status", "deleted"),
        [
            (Status.PRESENT, False),
            (Status.UNREACHABLE, False),
            (Status.PENDING_UPLOAD, False),
            (Status.DELETED, True),
        ],
    )
    def test_location_in_another_drive(
        self,
        drive: SourceDrive,
        other_status: str,
        *,
        deleted: bool,
    ) -> None:
        doc = in_drive(drive)
        DocumentLocationFactory(document=doc, status=other_status)
        assert self.ids(drive) == ({doc.pk} if deleted else set())

    def test_inactive_other_drive_still_counts(self, drive: SourceDrive) -> None:
        doc = in_drive(drive)
        DocumentLocationFactory(
            document=doc,
            drive=SourceDriveFactory(active=False),
        )
        assert self.ids(drive) == set()

    def test_in_two_drives_removed_together(self, drive: SourceDrive) -> None:
        other = SourceDriveFactory()
        doc = in_drive(drive)
        DocumentLocationFactory(document=doc, drive=other)
        assert self.ids(drive, other) == {doc.pk}
        assert self.ids(drive) == set()
        mark(other)
        assert self.ids(drive) == {doc.pk}

    def test_stored_original_is_kept(self, drive: SourceDrive) -> None:
        in_drive(drive, filename="0001.pdf")
        blank = in_drive(drive, filename="")
        assert self.ids(drive) == {blank.pk}

    def test_stored_version_is_kept(self, drive: SourceDrive) -> None:
        with_upload = in_drive(drive)
        DocumentFactory(root_document=with_upload, filename="v2.pdf")
        indexed_version = in_drive(drive)
        DocumentFactory(root_document=indexed_version, filename=None)
        assert self.ids(drive) == {indexed_version.pk}

    def test_already_in_the_trash(self, drive: SourceDrive) -> None:
        in_drive(drive).delete()
        assert self.ids(drive) == set()


class TestRun:
    def test_without_request_nothing_happens(self, drive: SourceDrive) -> None:
        doc = in_drive(drive)
        assert removal.run(SourceDrive, drive.pk) == removal.DONE
        assert removal.run(SourceDrive, 4711) == removal.DONE
        assert SourceDrive.objects.filter(pk=drive.pk).exists()
        assert alive(doc)

    def test_drive_with_documents(
        self,
        drive: SourceDrive,
        index: mock.MagicMock,
    ) -> None:
        only_here = in_drive(drive)
        version = DocumentFactory(root_document=only_here, filename=None)
        both = in_drive(drive)
        other = DocumentLocationFactory(document=both)
        stored = in_drive(drive, filename="0001.pdf")
        mark(drive)
        assert removal.run(SourceDrive, drive.pk) == removal.DONE
        assert not SourceDrive.objects.filter(pk=drive.pk).exists()
        assert not DocumentLocation.global_objects.filter(drive_id=drive.pk).exists()
        assert trashed(only_here)
        assert trashed(version)
        assert alive(both)
        assert alive(stored)
        assert list(both.source_locations.all()) == [other]
        batch = index.batch_update.return_value.__enter__.return_value
        removed = {call.args[0] for call in batch.remove.call_args_list}
        assert removed == {only_here.pk, version.pk}

    def test_works_in_batches(self, drive: SourceDrive, monkeypatch) -> None:
        monkeypatch.setattr(removal, "BATCH_SIZE", 2)
        docs = [in_drive(drive) for _ in range(5)]
        mark(drive)
        with mock.patch(
            "documents.bulk_edit.delete",
            wraps=bulk_edit.delete,
        ) as delete:
            assert removal.run(SourceDrive, drive.pk) == removal.DONE
        assert [len(call.args[0]) for call in delete.call_args_list] == [2, 2, 1]
        assert all(trashed(doc) for doc in docs)

    def test_stops_after_the_time_budget(
        self,
        drive: SourceDrive,
        monkeypatch,
    ) -> None:
        monkeypatch.setattr(removal, "TIME_BUDGET", 0)
        doc = in_drive(drive)
        mark(drive)
        assert removal.run(SourceDrive, drive.pk) == removal.CONTINUE
        assert alive(doc)
        assert SourceDrive.objects.filter(pk=drive.pk).exists()
        monkeypatch.setattr(removal, "TIME_BUDGET", 60)
        assert removal.run(SourceDrive, drive.pk) == removal.DONE
        assert trashed(doc)

    def test_document_appearing_before_the_final_delete(
        self,
        drive: SourceDrive,
    ) -> None:
        """A consumption that was already running stores its document late."""
        in_drive(drive)
        mark(drive)
        late: list[Document] = []
        original = removal._delete

        def delete(target, drives) -> bool:
            if not late:
                late.append(in_drive(drive))
            return original(target, drives)

        with mock.patch.object(removal, "_delete", delete):
            assert removal.run(SourceDrive, drive.pk) == removal.DONE
        assert trashed(late[0])
        assert not SourceDrive.objects.filter(pk=drive.pk).exists()

    def test_failure_keeps_the_request(self, drive: SourceDrive) -> None:
        doc = in_drive(drive)
        mark(drive)
        with (
            mock.patch("documents.bulk_edit.delete", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            removal.run(SourceDrive, drive.pk)
        assert removal.pending_removals() == ([], [drive.pk])
        assert removal.run(SourceDrive, drive.pk) == removal.DONE
        assert trashed(doc)

    def test_waits_for_a_running_sync(self, drive: SourceDrive) -> None:
        doc = in_drive(drive)
        mark(drive)
        with lock_for(drive).acquire():
            assert removal.run(SourceDrive, drive.pk) == removal.BUSY
        assert alive(doc)
        assert removal.run(SourceDrive, drive.pk) == removal.DONE

    def test_busy_drive_of_an_account_frees_the_other_locks(self) -> None:
        account = SourceAccountFactory()
        first = SourceDriveFactory(account=account)
        second = SourceDriveFactory(account=account)
        mark(account)
        with lock_for(second).acquire():
            assert removal.run(SourceAccount, account.pk) == removal.BUSY
            with lock_for(first).acquire(timeout=0):
                pass

    def test_account_with_all_drives(self) -> None:
        account = SourceAccountFactory()
        first = SourceDriveFactory(account=account)
        second = SourceDriveFactory(account=account)
        in_both = in_drive(first)
        DocumentLocationFactory(document=in_both, drive=second)
        in_other_account = in_drive(second)
        DocumentLocationFactory(document=in_other_account)
        mark(account)
        assert removal.run(SourceAccount, account.pk) == removal.DONE
        assert not SourceAccount.objects.filter(pk=account.pk).exists()
        assert not SourceDrive.objects.filter(account_id=account.pk).exists()
        assert trashed(in_both)
        assert alive(in_other_account)

    def test_account_marks_a_drive_added_meanwhile(self) -> None:
        account = SourceAccountFactory()
        mark(account)
        late = SourceDriveFactory(account=account)
        doc = in_drive(late)
        assert removal.run(SourceAccount, account.pk) == removal.DONE
        assert not SourceAccount.objects.filter(pk=account.pk).exists()
        assert trashed(doc)


class TestTrashAfterwards:
    def test_restored_document_keeps_its_data(self, drive: SourceDrive) -> None:
        doc = in_drive(drive, title="Invoice", content="text")
        mark(drive)
        removal.run(SourceDrive, drive.pk)
        Document.deleted_objects.get(pk=doc.pk).restore(strict=False)
        doc = Document.objects.get(pk=doc.pk)
        assert (doc.title, doc.content) == ("Invoice", "text")
        assert not DocumentLocation.global_objects.filter(document=doc).exists()

    def test_adding_the_source_again_reconnects(self, drive: SourceDrive) -> None:
        doc = in_drive(drive, checksum="a" * 64)
        mark(drive)
        removal.run(SourceDrive, drive.pk)
        again = SourceDriveFactory()
        match = find_duplicate(size=1, sha256="a" * 64)
        assert match is not None
        assert match.pk == doc.pk
        store_location(match, LocationSpec(again.pk, "/a.pdf", external_id="x"))
        assert alive(doc)

    def test_emptied_trash_ignores_nothing(self, drive: SourceDrive) -> None:
        other = SourceDriveFactory()
        doc = in_drive(drive)
        mark(drive)
        removal.run(SourceDrive, drive.pk)
        empty_trash([doc.pk])
        assert not Document.global_objects.filter(pk=doc.pk).exists()
        assert not IgnoredItem.objects.exists()
        assert SourceDrive.objects.filter(pk=other.pk).exists()


class TestRunningWork:
    def test_no_new_consumption_for_a_drive_being_removed(
        self,
        drive: SourceDrive,
    ) -> None:
        mark(drive)
        spec = LocationSpec(drive.pk, "/a.pdf", external_id="x")
        input_doc = mock.Mock(source_location=spec.as_dict())
        with (
            mock.patch("sources.consumer.check_borrowed_copy"),
            pytest.raises(IndexOnlyError, match="is being removed"),
        ):
            index_only_plugins(input_doc, [])

    def test_backlog_is_not_fed(self, drive: SourceDrive) -> None:
        from sources import backlog

        PendingItem.objects.create(drive=drive, key="x", path="/x.pdf")
        mark(drive)
        assert backlog.claim_next() is None

    @pytest.mark.django_db(transaction=True)
    def test_consumption_ending_after_the_removal_leaves_no_document(
        self,
        drive: SourceDrive,
    ) -> None:
        spec = LocationSpec(drive.pk, "/late.pdf", external_id="late")
        mark(drive)
        removal.run(SourceDrive, drive.pk)
        with pytest.raises(IntegrityError), transaction.atomic():
            store_location(DocumentFactory(filename=None), spec)
        assert not Document.global_objects.exists()

    def test_running_sync_is_asked_to_stop(self, drive: SourceDrive, queued) -> None:
        runner = SyncRunner(drive)
        assert not runner._marker.exists()
        removal.request_drive_removal(drive)
        assert runner._marker.exists()


class TestTasks:
    def test_drive_and_account(self) -> None:
        drive = SourceDriveFactory()
        account = SourceDriveFactory().account
        mark(drive)
        mark(account)
        assert tasks.remove_drive(drive.pk) == removal.DONE
        assert tasks.remove_account(account.pk) == removal.DONE
        assert not SourceDrive.objects.exists()

    def test_continues_with_a_new_task(self, drive: SourceDrive, queued) -> None:
        with mock.patch("sources.removal.run", return_value=removal.CONTINUE):
            tasks.remove_drive(drive.pk)
        queued.drive.assert_called_once_with(drive.pk)

    def test_retries_while_a_sync_runs(self, drive: SourceDrive) -> None:
        with (
            mock.patch("sources.removal.run", return_value=removal.BUSY),
            mock.patch.object(
                tasks.remove_drive,
                "retry",
                side_effect=Retry(),
            ) as retry,
        ):
            with pytest.raises(Retry):
                tasks.remove_drive(drive.pk)
            retry.assert_called_once_with(countdown=tasks.REMOVAL_RETRY_SECONDS)
            tasks.remove_drive.push_request(retries=tasks.REMOVAL_MAX_RETRIES)
            try:
                assert tasks.remove_drive.run(drive.pk) == removal.BUSY
            finally:
                tasks.remove_drive.pop_request()

    def test_periodic_run_resumes(self, drive: SourceDrive, queued) -> None:
        account = SourceDriveFactory().account
        SourceDriveFactory()
        mark(drive)
        mark(account)
        with (
            mock.patch("sources.tasks.sync_drive.delay") as sync,
            mock.patch("sources.tasks.feed_backlog.delay"),
        ):
            tasks.sync_all_drives()
        queued.drive.assert_called_once_with(drive.pk)
        queued.account.assert_called_once_with(account.pk)
        assert sync.call_count == 1


class TestApi:
    @pytest.fixture
    def staff(self):
        return UserFactory(username="staff", is_staff=True)

    @pytest.fixture
    def staff_client(self, rest_api_client: APIClient, staff) -> APIClient:
        rest_api_client.force_authenticate(staff)
        return rest_api_client

    def grant_delete(self, user) -> None:
        user.user_permissions.add(Permission.objects.get(codename="delete_document"))

    @pytest.mark.parametrize("query", ["", "?delete_documents=false"])
    def test_default_keeps_documents(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        queued,
        query: str,
    ) -> None:
        doc = in_drive(drive)
        response = admin_client.delete(f"{API}/drives/{drive.pk}/{query}")
        assert response.status_code == 204
        assert not SourceDrive.objects.exists()
        assert alive(doc)
        queued.drive.assert_not_called()

    def test_typo_deletes_nothing(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
    ) -> None:
        response = admin_client.delete(
            f"{API}/drives/{drive.pk}/?delete_documents=yep",
        )
        assert response.status_code == 400
        assert SourceDrive.objects.exists()

    def test_drive_with_documents(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        queued,
        django_capture_on_commit_callbacks,
    ) -> None:
        doc = in_drive(drive)
        url = f"{API}/drives/{drive.pk}/"
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.delete(f"{url}?delete_documents=true")
        assert response.status_code == 202
        queued.drive.assert_called_once_with(drive.pk)
        assert alive(doc)
        data = admin_client.get(url).json()
        assert data["health"] == "removing"
        assert data["active"] is False
        # a second request (with or without the option) only continues it
        requested = SourceDrive.objects.get().removal_requested_at
        with django_capture_on_commit_callbacks(execute=True):
            assert admin_client.delete(url).status_code == 202
        assert queued.drive.call_count == 2
        assert SourceDrive.objects.get().removal_requested_at == requested

    def test_account_with_documents(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        queued,
        django_capture_on_commit_callbacks,
    ) -> None:
        url = f"{API}/accounts/{drive.account_id}/"
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.delete(f"{url}?delete_documents=1")
        assert response.status_code == 202
        queued.account.assert_called_once_with(drive.account_id)
        assert admin_client.get(url).json()["removing"] is True
        drive.refresh_from_db()
        assert drive.removing
        assert not drive.active

    def test_account_is_not_deleted_while_a_drive_is_being_removed(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
    ) -> None:
        mark(drive)
        response = admin_client.delete(f"{API}/accounts/{drive.account_id}/")
        assert response.status_code == 409
        assert response.json()["code"] == "removing"
        assert SourceDrive.objects.exists()

    def test_no_changes_while_being_removed(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
    ) -> None:
        mark(drive.account)
        for url, body in (
            (f"{API}/drives/{drive.pk}/", {"active": True}),
            (f"{API}/accounts/{drive.account_id}/", {"name": "x"}),
        ):
            response = admin_client.patch(url, body, format="json")
            assert response.status_code == 409, response.json()
            assert response.json()["code"] == "removing"
        response = admin_client.post(
            f"{API}/drives/",
            {"account": drive.account_id, "external_id": "new", "name": "New"},
            format="json",
        )
        assert response.status_code == 400
        assert "account" in response.json()

    def test_summary(self, admin_client: APIClient, drive: SourceDrive) -> None:
        in_drive(drive)
        in_drive(drive)
        DocumentLocationFactory(document=in_drive(drive))
        in_drive(drive, filename="0001.pdf")
        in_drive(drive).delete()
        expected = {
            "documents_only_here": 2,
            "documents_elsewhere": 1,
            "documents_stored": 1,
            "can_delete_documents": True,
        }
        for path in (f"drives/{drive.pk}", f"accounts/{drive.account_id}"):
            response = admin_client.get(f"{API}/{path}/removal/")
            assert response.status_code == 200
            assert response.json() == expected

    def test_summary_needs_an_admin(
        self,
        user_client: APIClient,
        drive: SourceDrive,
    ) -> None:
        response = user_client.get(f"{API}/drives/{drive.pk}/removal/")
        assert response.status_code == 403

    def test_staff_without_delete_permission(
        self,
        staff_client: APIClient,
        drive: SourceDrive,
        queued,
    ) -> None:
        in_drive(drive)
        url = f"{API}/drives/{drive.pk}/"
        summary = staff_client.get(f"{url}removal/").json()
        assert summary["can_delete_documents"] is False
        assert staff_client.delete(f"{url}?delete_documents=true").status_code == 403
        drive.refresh_from_db()
        assert not drive.removing
        assert drive.active
        queued.drive.assert_not_called()
        # removing the source alone stays possible
        assert staff_client.delete(url).status_code == 204

    def test_staff_and_documents_of_others(
        self,
        staff_client: APIClient,
        staff,
        drive: SourceDrive,
        queued,
    ) -> None:
        self.grant_delete(staff)
        url = f"{API}/drives/{drive.pk}/"
        in_drive(drive)
        in_drive(drive, owner=staff)
        foreign = in_drive(drive, owner=UserFactory())
        assert staff_client.delete(f"{url}?delete_documents=true").status_code == 403
        assign_perm("delete_document", staff, foreign)
        assert staff_client.get(f"{url}removal/").json()["can_delete_documents"]
        assert staff_client.delete(f"{url}?delete_documents=true").status_code == 202


def test_mark_is_a_timestamp(drive: SourceDrive, queued) -> None:
    before = timezone.now()
    removal.request_drive_removal(drive)
    drive.refresh_from_db()
    assert before <= drive.removal_requested_at <= before + datetime.timedelta(1)
