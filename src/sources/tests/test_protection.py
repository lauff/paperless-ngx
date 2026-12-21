"""Protection of originals: no renaming/moving (#49), deleting only removes the
index entry (#50)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from documents import tasks
from documents.file_moves import move_files_for_document
from documents.models import Correspondent
from documents.models import Document
from documents.models import StoragePath
from sources import indexer as indexer_module
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import SourceAccount
from sources.services import create_drive
from sources.sync import SyncRunner
from sources.sync import request_full_resync

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from paperless_testing.dirs import PaperlessDirs

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"


def tree_state(root: Path) -> dict[str, tuple[str, int]]:
    state: dict[str, tuple[str, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_dir():
            state[rel + "/"] = ("dir", 0)
        else:
            state[rel] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                path.stat().st_mtime_ns,
            )
    return state


def files_below(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


@pytest.fixture
def mount(tmp_path: Path, simple_digital_pdf_file: Path) -> Path:
    root = tmp_path / "share"
    (root / "Taxes").mkdir(parents=True)
    shutil.copy2(simple_digital_pdf_file, root / "Taxes" / "notice.pdf")
    shutil.copy2(SAMPLES / "simple.png", root / "scan.png")
    return root


@pytest.fixture
def drive(db: None, mount: Path):
    account = SourceAccount.objects.create(adapter_type="local", name="NAS")
    return create_drive(
        account,
        external_id=str(mount),
        name="Share",
        short_name="share",
    )


@pytest.fixture
def indexed(
    paperless_dirs: PaperlessDirs,
    drive,
    mount: Path,
    monkeypatch,
    fake_progress_manager,
):
    """Sync the share once, consuming synchronously."""
    monkeypatch.setattr(
        indexer_module,
        "dispatch_consume",
        lambda doc, overrides: tasks.consume_file(doc, overrides),
    )
    SyncRunner(drive).run(raise_errors=True)
    assert Document.objects.count() == 2
    return {
        loc.path: loc.document
        for loc in DocumentLocation.objects.select_related("document")
    }


def sync(drive) -> dict:
    result = SyncRunner(drive).run(raise_errors=True)
    assert result.status == "ok", result.error
    return result.counts


@pytest.mark.django_db
class TestNoRenamingOrMoving:
    """#49: FILENAME_FORMAT, storage paths and metadata changes never move originals."""

    def test_metadata_and_storage_path_changes(
        self,
        settings: Settings,
        paperless_dirs: PaperlessDirs,
        indexed: dict,
        mount: Path,
        django_capture_on_commit_callbacks,
    ) -> None:
        settings.FILENAME_FORMAT = "{correspondent}/{title}"
        before = tree_state(mount)
        document = indexed["/Taxes/notice.pdf"]
        with django_capture_on_commit_callbacks(execute=True):
            document.title = "Renamed"
            document.correspondent = Correspondent.objects.create(name="Tax office")
            document.storage_path = StoragePath.objects.create(
                name="Archive",
                path="archive/{created_year}/{title}",
            )
            document.save()
        document.refresh_from_db()
        assert document.filename is None
        assert document.storage_path.name == "Archive"  # kept as metadata
        assert files_below(paperless_dirs.originals_dir) == []
        assert tree_state(mount) == before

    def test_file_mover_skips_indexed_documents(
        self,
        indexed: dict,
        mount: Path,
    ) -> None:
        before = tree_state(mount)
        for document in indexed.values():
            assert move_files_for_document(document.pk) is None
        assert tree_state(mount) == before

    def test_archive_is_still_renamed_by_upstream_rules_only_in_media(
        self,
        paperless_dirs: PaperlessDirs,
        indexed: dict,
        mount: Path,
    ) -> None:
        # The archive of an indexed scan lives in media/archive, never in the source.
        document = indexed["/scan.png"]
        assert document.has_archive_version
        assert document.archive_path.is_relative_to(paperless_dirs.archive_dir)
        assert not document.archive_path.is_relative_to(mount)


@pytest.mark.django_db
class TestDeletingOnlyRemovesTheIndexEntry:
    """#50"""

    def test_trash_and_empty_trash_keep_the_original(
        self,
        paperless_dirs: PaperlessDirs,
        indexed: dict,
        mount: Path,
    ) -> None:
        before = tree_state(mount)
        document = indexed["/scan.png"]
        archive, thumbnail = document.archive_path, document.thumbnail_path
        assert archive.is_file()
        assert thumbnail.is_file()

        document.delete()
        assert IgnoredItem.objects.count() == 0  # trash is undoable
        tasks.empty_trash([document.pk])

        assert not Document.global_objects.filter(pk=document.pk).exists()
        assert not archive.exists()
        assert not thumbnail.exists()
        assert tree_state(mount) == before

    def test_empty_trash_dir_does_not_skip_cleanup(
        self,
        settings: Settings,
        tmp_path: Path,
        paperless_dirs: PaperlessDirs,
        indexed: dict,
        mount: Path,
    ) -> None:
        # Upstream moves the original to EMPTY_TRASH_DIR and gives up on the
        # other files when that fails; indexed documents have no original.
        settings.EMPTY_TRASH_DIR = tmp_path / "empty-trash"
        settings.EMPTY_TRASH_DIR.mkdir()
        before = tree_state(mount)
        document = indexed["/scan.png"]
        archive, thumbnail = document.archive_path, document.thumbnail_path
        document.delete()
        tasks.empty_trash([document.pk])
        assert not archive.exists()
        assert not thumbnail.exists()
        assert list(settings.EMPTY_TRASH_DIR.iterdir()) == []
        assert tree_state(mount) == before

    def test_deleted_document_does_not_come_back(
        self,
        drive,
        indexed: dict,
        mount: Path,
    ) -> None:
        document = indexed["/Taxes/notice.pdf"]
        location = DocumentLocation.objects.get(document=document)
        document.delete()
        tasks.empty_trash([document.pk])

        ignored = IgnoredItem.objects.get()
        assert ignored.drive == drive
        assert ignored.external_id == location.external_id
        assert ignored.path == "/Taxes/notice.pdf"
        assert ignored.reason == IgnoredItem.Reason.DELETED

        request_full_resync(drive)
        counts = sync(drive)
        assert counts["ignored"] == 1
        assert not Document.objects.filter(title="notice").exists()
        assert (mount / "Taxes" / "notice.pdf").is_file()

    def test_trashed_document_stays_restorable(self, drive, indexed: dict) -> None:
        document = indexed["/Taxes/notice.pdf"]
        document.delete()
        request_full_resync(drive)
        counts = sync(drive)
        assert counts["trashed"] == 1
        Document.global_objects.get(pk=document.pk).restore(strict=False)
        assert DocumentLocation.objects.get(document=document).status == "present"

    def test_setting_off_lets_files_come_back(
        self,
        settings: Settings,
        drive,
        indexed: dict,
    ) -> None:
        settings.SOURCES_IGNORE_DELETED = False
        document = indexed["/Taxes/notice.pdf"]
        document.delete()
        tasks.empty_trash([document.pk])
        assert not IgnoredItem.objects.exists()
        request_full_resync(drive)
        counts = sync(drive)
        assert counts["queued"] == 1
        assert Document.objects.filter(title="notice").exists()

    def test_files_already_gone_are_not_ignored(
        self,
        drive,
        indexed: dict,
        mount: Path,
    ) -> None:
        # The sync trashed the document because its file disappeared; emptying
        # the trash must not block the file if it comes back later.
        document = indexed["/scan.png"]
        (mount / "scan.png").unlink()
        sync(drive)
        assert Document.deleted_objects.filter(pk=document.pk).exists()
        tasks.empty_trash([document.pk])
        assert not IgnoredItem.objects.exists()

    def test_all_copies_of_a_deleted_document_are_ignored(
        self,
        drive,
        indexed: dict,
        mount: Path,
    ) -> None:
        shutil.copy2(mount / "scan.png", mount / "Taxes" / "scan copy.png")
        sync(drive)
        document = indexed["/scan.png"]
        assert DocumentLocation.objects.filter(document=document).count() == 2
        document.delete()
        tasks.empty_trash([document.pk])
        assert sorted(IgnoredItem.objects.values_list("path", flat=True)) == [
            "/Taxes/scan copy.png",
            "/scan.png",
        ]
