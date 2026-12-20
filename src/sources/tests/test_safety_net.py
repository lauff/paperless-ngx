"""Safety net: nothing below a source folder is ever written (#52)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from documents import tasks
from documents.file_handling import create_source_path_directory
from documents.file_handling import delete_empty_directories
from documents.file_moves import _validate_move
from documents.models import Correspondent
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from documents.tasks import update_document_content_maybe_archive_file
from documents.views import execute_bulk_operation
from sources import protection
from sources.checks import source_roots_check
from sources.models import SourceAccount
from sources.protection import ProtectedSourcePathError
from sources.protection import ensure_not_in_source
from sources.protection import source_roots
from sources.services import create_drive
from sources.testing.factories import SourceDriveFactory
from sources.tests import test_protection
from sources.tests.test_protection import tree_state

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs


# Shared fixtures: a local share with two files, its drive, and the share
# indexed once (see test_protection).
mount = test_protection.mount
drive = test_protection.drive
indexed = test_protection.indexed


@pytest.fixture(autouse=True)
def fresh_roots() -> Iterator[None]:
    protection.invalidate_roots()
    yield
    protection.invalidate_roots()


# --------------------------------------------------------------------------
# Protected folders
# --------------------------------------------------------------------------


@pytest.mark.django_db
class TestSourceRoots:
    def test_local_drive_root(self, drive, mount: Path) -> None:
        assert source_roots() == (mount.resolve(),)

    def test_root_path_below_mount(self, mount: Path) -> None:
        account = SourceAccount.objects.create(adapter_type="local", name="NAS")
        create_drive(
            account,
            external_id=str(mount),
            root_path="/Taxes",
            name="Taxes",
            short_name="taxes",
        )
        assert source_roots() == ((mount / "Taxes").resolve(),)

    def test_inactive_drives_are_protected_too(self, drive, mount: Path) -> None:
        drive.active = False
        drive.save()
        assert source_roots() == (mount.resolve(),)

    def test_remote_and_unknown_adapters_have_no_folder(self) -> None:
        SourceDriveFactory(account__adapter_type="dummy")
        SourceDriveFactory(account__adapter_type="no-such-adapter")
        assert source_roots() == ()

    def test_cache_is_invalidated_by_drive_changes(
        self,
        drive,
        mount: Path,
        tmp_path: Path,
    ) -> None:
        assert source_roots() == (mount.resolve(),)
        other = tmp_path / "other"
        other.mkdir()
        drive.external_id = str(other)
        drive.save()
        assert source_roots() == (other.resolve(),)
        drive.delete()
        assert source_roots() == ()

    def test_cached_between_calls(
        self,
        drive,
        django_assert_num_queries,
    ) -> None:
        source_roots()
        with django_assert_num_queries(0):
            source_roots()

    def test_database_error_protects_nothing(self) -> None:
        with mock.patch.object(protection, "_load_roots", side_effect=RuntimeError):
            assert source_roots() == ()


@pytest.mark.django_db
class TestEnsureNotInSource:
    def test_inside_and_root_itself(self, drive, mount: Path) -> None:
        for path in (mount, mount / "Taxes" / "notice.pdf", mount / "new" / "x"):
            with pytest.raises(ProtectedSourcePathError):
                ensure_not_in_source(path)

    def test_is_a_permission_error(self, drive, mount: Path) -> None:
        with pytest.raises(PermissionError):
            ensure_not_in_source(mount / "x")

    def test_outside_allowed(self, drive, mount: Path, tmp_path: Path) -> None:
        ensure_not_in_source(
            tmp_path / "media" / "x.pdf",
            mount.parent / (mount.name + "2") / "x",  # same prefix, other folder
            None,
        )

    def test_symlink_into_source_is_resolved(
        self,
        drive,
        mount: Path,
        tmp_path: Path,
    ) -> None:
        link = tmp_path / "innocent"
        link.symlink_to(mount)
        with pytest.raises(ProtectedSourcePathError):
            ensure_not_in_source(link / "Taxes" / "notice.pdf")

    def test_logs_error(self, drive, mount: Path, caplog) -> None:
        with pytest.raises(ProtectedSourcePathError):
            ensure_not_in_source(mount / "x", action="delete")
        assert "Refusing to delete" in caplog.text


# --------------------------------------------------------------------------
# Upstream helpers refuse source folders
# --------------------------------------------------------------------------


@pytest.mark.django_db
class TestUpstreamHelpers:
    def test_create_directory(self, drive, mount: Path) -> None:
        target = mount / "new-folder" / "file.pdf"
        with pytest.raises(ProtectedSourcePathError):
            create_source_path_directory(target)
        assert not target.parent.exists()

    def test_delete_empty_directories(self, drive, mount: Path) -> None:
        empty = mount / "Empty" / "Deeper"
        empty.mkdir(parents=True)
        with pytest.raises(ProtectedSourcePathError):
            delete_empty_directories(empty, root=mount)
        assert empty.is_dir()

    def test_delete_empty_directories_outside_still_works(
        self,
        drive,
        tmp_path: Path,
    ) -> None:
        root = tmp_path / "originals"
        empty = root / "a" / "b"
        empty.mkdir(parents=True)
        delete_empty_directories(empty, root=root)
        assert not (root / "a").exists()

    def test_move_from_or_into_source(
        self,
        drive,
        mount: Path,
        paperless_dirs: PaperlessDirs,
    ) -> None:
        document = Document(pk=1, title="x")
        inside = mount / "Taxes" / "notice.pdf"
        outside = paperless_dirs.originals_dir / "x.pdf"
        with pytest.raises(ProtectedSourcePathError):
            _validate_move(document, inside, outside, paperless_dirs.originals_dir)
        with pytest.raises(ProtectedSourcePathError):
            _validate_move(document, outside, inside, mount)
        assert inside.is_file()

    @pytest.mark.parametrize("trash_dir", [False, True])
    def test_document_cleanup_never_touches_source_file(
        self,
        drive,
        mount: Path,
        settings: Settings,
        paperless_dirs: PaperlessDirs,
        tmp_path: Path,
        *,
        trash_dir: bool,
    ) -> None:
        """Simulates an upstream bug: a document whose stored original points
        into a source folder (here by a misconfigured ORIGINALS_DIR)."""
        from documents.signals.handlers import cleanup_document_deletion

        settings.ORIGINALS_DIR = mount / "Taxes"
        settings.EMPTY_TRASH_DIR = tmp_path / "trash" if trash_dir else None
        if trash_dir:
            settings.EMPTY_TRASH_DIR.mkdir()
        document = Document(
            pk=99,
            title="bug",
            checksum="x",
            mime_type="application/pdf",
            filename="notice.pdf",
        )
        before = tree_state(mount)
        if trash_dir:
            # Upstream catches OSError here and skips the cleanup.
            cleanup_document_deletion(sender=Document, instance=document)
        else:
            with pytest.raises(ProtectedSourcePathError):
                cleanup_document_deletion(sender=Document, instance=document)
        assert tree_state(mount) == before


@pytest.mark.django_db
class TestSystemCheck:
    def test_separate_folders_ok(self, drive) -> None:
        assert source_roots_check() == []

    @pytest.mark.parametrize("name", ["MEDIA_ROOT", "CONSUMPTION_DIR", "DATA_DIR"])
    def test_overlap_is_error(
        self,
        drive,
        mount: Path,
        settings: Settings,
        name: str,
    ) -> None:
        setattr(settings, name, mount / "paperless")
        errors = source_roots_check()
        assert [e.id for e in errors] == ["sources.E002"]
        assert name in errors[0].msg

    def test_source_inside_media_is_error(
        self,
        drive,
        mount: Path,
        settings: Settings,
    ) -> None:
        settings.MEDIA_ROOT = mount.parent
        assert [e.id for e in source_roots_check()] == ["sources.E002"]


# --------------------------------------------------------------------------
# End to end: every document operation, source unchanged
# --------------------------------------------------------------------------


def _run_bulk_synchronously():
    return mock.patch(
        "documents.views.execute_bulk_operation.apply_async",
        side_effect=lambda *, kwargs, headers: (
            execute_bulk_operation(**kwargs),
            mock.Mock(id="task"),
        )[1],
    )


@pytest.mark.django_db
class TestAllOperationsLeaveSourceUnchanged:
    """Fails as soon as any document operation changes a file in the source."""

    def test_snapshot_detects_changes(self, mount: Path) -> None:
        before = tree_state(mount)
        target = mount / "Taxes" / "notice.pdf"
        os.utime(target, ns=(0, 0))
        assert tree_state(mount) != before

    def test_api_operations(
        self,
        admin_client: APIClient,
        indexed: dict,
        mount: Path,
        settings: Settings,
        django_capture_on_commit_callbacks,
    ) -> None:
        settings.FILENAME_FORMAT = "{correspondent}/{title}"
        settings.EMAIL_ENABLED = True
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        for path in mount.rglob("*"):
            if path.is_file():
                path.chmod(0o444)
        before = tree_state(mount)
        doc = indexed["/Taxes/notice.pdf"]
        image = indexed["/scan.png"]
        pk = doc.pk
        tag = Tag.objects.create(name="tag")
        correspondent = Correspondent.objects.create(name="Office")
        storage = StoragePath.objects.create(name="sp", path="moved/{title}")

        def api(method: str, url: str, data=None, expected=(200, 201, 204)):
            with django_capture_on_commit_callbacks(execute=True):
                response = getattr(admin_client, method)(url, data, format="json")
            if hasattr(response, "streaming_content"):
                b"".join(response.streaming_content)
            assert response.status_code in expected, (url, response.content)
            return response

        with _run_bulk_synchronously():
            # Metadata edits, incl. everything that would rename a stored file.
            api(
                "patch",
                f"/api/documents/{pk}/",
                {
                    "title": "Renamed",
                    "correspondent": correspondent.pk,
                    "storage_path": storage.pk,
                    "tags": [tag.pk],
                },
            )
            for method, parameters in [
                ("set_correspondent", {"correspondent": None}),
                ("add_tag", {"tag": tag.pk}),
                ("remove_tag", {"tag": tag.pk}),
                ("set_storage_path", {"storage_path": None}),
                ("set_permissions", {"set_permissions": {}, "owner": None}),
            ]:
                api(
                    "post",
                    "/api/documents/bulk_edit/",
                    {
                        "documents": [pk, image.pk],
                        "method": method,
                        "parameters": parameters,
                    },
                )
            # Blocked page and file operations (#51).
            for url, payload in [
                ("/api/documents/rotate/", {"documents": [pk], "degrees": 90}),
                ("/api/documents/merge/", {"documents": [pk, image.pk]}),
                (
                    "/api/documents/remove_password/",
                    {"documents": [pk], "password": "x"},
                ),
            ]:
                api("post", url, payload, expected=(400,))
            # Reading.
            for suffix in ("download/", "preview/", "metadata/", "thumb/", "notes/"):
                api("get", f"/api/documents/{pk}/{suffix}")
            api(
                "post",
                "/api/documents/bulk_download/",
                {"documents": [pk, image.pk], "content": "both"},
            )
            api(
                "post",
                "/api/documents/email/",
                {
                    "documents": [pk],
                    "addresses": "a@example.com",
                    "subject": "s",
                    "message": "m",
                    "use_archive_version": False,
                },
            )
            api("post", f"/api/documents/{pk}/notes/", {"note": "hello"})
            # Reprocess (runs as task in production).
            update_document_content_maybe_archive_file(pk)
            # Trash, restore, trash again, empty trash.
            api("delete", f"/api/documents/{pk}/")
            api("post", "/api/trash/", {"documents": [pk], "action": "restore"})
            api("delete", f"/api/documents/{pk}/")
            api("post", "/api/trash/", {"documents": [pk], "action": "empty"})
            api(
                "post",
                "/api/documents/bulk_edit/",
                {"documents": [image.pk], "method": "delete", "parameters": {}},
            )
            api("post", "/api/trash/", {"documents": [image.pk], "action": "empty"})

        assert Document.global_objects.count() == 0
        assert tree_state(mount) == before

    def test_upstream_consumption_never_deletes_a_source_file(
        self,
        drive,
        mount: Path,
        paperless_dirs: PaperlessDirs,
        fake_progress_manager,
    ) -> None:
        """Upstream consumption deletes its input. If a source file were ever
        consumed directly (e.g. a consume folder inside a source, which the
        system check reports), the safety net fails the consumption instead."""
        from documents.consumer import ConsumerError
        from documents.data_models import ConsumableDocument
        from documents.data_models import DocumentSource

        before = tree_state(mount)
        with pytest.raises(ConsumerError, match="source folder"):
            tasks.consume_file(
                ConsumableDocument(
                    source=DocumentSource.ConsumeFolder,
                    original_file=mount / "Taxes" / "notice.pdf",
                ),
                None,
            )
        assert tree_state(mount) == before
        assert not Document.objects.exists(), "the transaction is rolled back"
