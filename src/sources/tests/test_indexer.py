"""Event handling and pre-download filter (#33, #34).

End to end with the local folder adapter: ``SyncRunner`` -> ``IndexingHandler``
-> index-only consumer (run synchronously instead of through Celery).
"""

from __future__ import annotations

import datetime
import hashlib
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from documents import tasks
from documents.models import Correspondent
from documents.models import Document
from documents.models import Tag
from sources import indexer as indexer_module
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.adapters import SourceAdapter
from sources.adapters import SourceItem
from sources.indexer import IndexingHandler
from sources.indexer import workflow_path
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import SourceAccount
from sources.services import add_rule
from sources.services import create_drive
from sources.sync import SyncRunner
from sources.sync import request_full_resync

if TYPE_CHECKING:
    from paperless_testing.dirs import PaperlessDirs

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
SIMPLE_PNG = SAMPLES / "simple.png"
SIMPLE_JPG = SAMPLES / "simple.jpg"


def tree_state(root: Path) -> dict[str, tuple[str, int]]:
    """Content hash and mtime of every file and the set of directories."""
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


def originals(dirs: PaperlessDirs) -> list[Path]:
    return [p for p in dirs.originals_dir.rglob("*") if p.is_file()]


@pytest.fixture
def mount(tmp_path: Path, simple_digital_pdf_file: Path) -> Path:
    root = tmp_path / "share"
    (root / "Taxes").mkdir(parents=True)
    (root / "Pictures").mkdir()
    shutil.copy2(simple_digital_pdf_file, root / "Taxes" / "notice.pdf")
    shutil.copy2(SIMPLE_PNG, root / "scan.png")
    shutil.copy2(SIMPLE_JPG, root / "Pictures" / "holiday.jpg")
    (root / "movie.mp4").write_bytes(b"\x00" * 64)
    (root / "notes.xyz").write_text("not a document")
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
def consumed(monkeypatch: pytest.MonkeyPatch, fake_progress_manager) -> list:
    """Run consumptions synchronously and record their inputs."""
    calls: list = []

    def run_now(input_doc, overrides) -> None:
        calls.append((input_doc, overrides))
        tasks.consume_file(input_doc, overrides)

    monkeypatch.setattr(indexer_module, "dispatch_consume", run_now)
    return calls


@pytest.fixture
def no_source_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("adapter write method called")

    monkeypatch.setattr(SourceAdapter, "upload", forbidden)


def sync(drive):
    result = SyncRunner(drive).run(raise_errors=True)
    assert result.status == "ok", result.error
    return result.counts


def doc_at(path: str) -> Document:
    return DocumentLocation.objects.get(path=path, status="present").document


@pytest.mark.django_db
@pytest.mark.usefixtures("paperless_dirs", "no_source_writes")
class TestSyncEndToEnd:
    def test_initial_sync_indexes_documents_only(
        self,
        paperless_dirs: PaperlessDirs,
        drive,
        mount: Path,
        consumed: list,
        mocker,
    ) -> None:
        before = tree_state(mount)
        borrow = mocker.spy(IndexingHandler, "borrow")

        counts = sync(drive)

        assert counts["queued"] == 2
        assert counts["filtered"] == 3  # photo folder, video, unknown type
        # Excluded files were never downloaded.
        borrowed = sorted(call.args[1].path for call in borrow.call_args_list)
        assert borrowed == ["/Taxes/notice.pdf", "/scan.png"]
        assert Document.objects.count() == 2
        assert doc_at("/Taxes/notice.pdf").title == "notice"
        assert doc_at("/scan.png").title == "scan"
        assert originals(paperless_dirs) == []
        assert tree_state(mount) == before
        # The consumer saw the workflow path and the borrowed copies are gone.
        assert sorted(str(c[0].original_path) for c in consumed) == [
            "/share/Taxes/notice.pdf",
            "/share/scan.png",
        ]
        assert not any(c[0].original_file.exists() for c in consumed)

    def test_second_run_without_changes_does_nothing(self, drive, consumed) -> None:
        sync(drive)
        counts = sync(drive)
        assert counts["queued"] == 0
        assert len(consumed) == 2

    def test_copy_is_a_document_of_its_own(
        self,
        drive,
        mount: Path,
        consumed: list,
    ) -> None:
        sync(drive)
        original = doc_at("/Taxes/notice.pdf")
        original.tags.add(Tag.objects.create(name="Taxes"))
        (mount / "Archive").mkdir()
        shutil.copy2(
            mount / "Taxes" / "notice.pdf",
            mount / "Archive" / "notice copy.pdf",
        )

        counts = sync(drive)

        assert counts["queued"] == 1
        copy = doc_at("/Archive/notice copy.pdf")
        assert copy != original
        assert copy.checksum == original.checksum
        assert not copy.tags.exists()
        assert doc_at("/Taxes/notice.pdf") == original
        assert Document.objects.count() == 3

    def test_new_file_ids_keep_the_documents(
        self,
        drive,
        mount: Path,
        consumed: list,
    ) -> None:
        """E.g. a folder on another disk: every file gets another ID."""
        sync(drive)
        before = dict(DocumentLocation.objects.values_list("path", "document_id"))
        trashed = doc_at("/scan.png")
        trashed.delete()
        for location in DocumentLocation.global_objects.all():
            location.external_id = f"old-{location.pk}"
            location.save()
        request_full_resync(drive)

        counts = sync(drive)

        assert counts["unchanged"] == 1
        assert counts["trashed"] == 1
        assert counts["deleted"] == 0
        rows = DocumentLocation.global_objects.all()
        assert dict(rows.values_list("path", "document_id")) == before
        assert not rows.filter(external_id__startswith="old-").exists()
        assert not Document.objects.filter(pk=trashed.pk).exists()
        assert len(consumed) == 2

    def test_move_keeps_document_and_metadata(
        self,
        drive,
        mount: Path,
        consumed,
    ) -> None:
        sync(drive)
        document = doc_at("/Taxes/notice.pdf")
        document.tags.add(Tag.objects.create(name="Taxes"))
        (mount / "Taxes" / "2026").mkdir()
        (mount / "Taxes" / "notice.pdf").rename(
            mount / "Taxes" / "2026" / "Notice 2026.pdf",
        )

        counts = sync(drive)

        assert counts["moved"] == 1
        location = DocumentLocation.objects.get(document=document)
        assert location.path == "/Taxes/2026/Notice 2026.pdf"
        assert location.file_name == "Notice 2026.pdf"
        assert [t.name for t in Document.objects.get(pk=document.pk).tags.all()] == [
            "Taxes",
        ]
        assert len(consumed) == 2  # no reprocessing

    def test_modified_single_file_becomes_new_version(
        self,
        drive,
        mount: Path,
        consumed: list,
    ) -> None:
        sync(drive)
        document = doc_at("/scan.png")
        document.correspondent = Correspondent.objects.create(name="Bank")
        document.save()
        shutil.copy2(SIMPLE_JPG, mount / "scan.png")

        counts = sync(drive)

        assert counts["modified"] == 1
        location = DocumentLocation.objects.get(path="/scan.png")
        assert location.document_id == document.pk
        version = Document.objects.get(root_document=document)
        assert location.sha256 == version.checksum
        document.refresh_from_db()
        assert document.correspondent.name == "Bank"

    def test_modified_copy_becomes_a_version_of_its_own_document(
        self,
        drive,
        mount: Path,
        consumed,
    ) -> None:
        shutil.copy2(mount / "scan.png", mount / "Taxes" / "scan copy.png")
        sync(drive)
        original = doc_at("/scan.png")
        copy = doc_at("/Taxes/scan copy.png")
        assert copy != original
        shutil.copy2(SIMPLE_JPG, mount / "Taxes" / "scan copy.png")

        counts = sync(drive)

        assert counts["modified"] == 1
        assert doc_at("/Taxes/scan copy.png") == copy
        assert Document.objects.get(root_document=copy).mime_type == "image/jpeg"
        assert doc_at("/scan.png") == original
        assert not Document.objects.filter(root_document=original).exists()

    def test_change_to_the_content_of_another_file(
        self,
        drive,
        mount: Path,
        consumed,
    ) -> None:
        """It stays the document of its file, whatever the file contains."""
        (mount / "Taxes" / "second.jpg").write_bytes(SIMPLE_JPG.read_bytes())
        sync(drive)
        second, scan = doc_at("/Taxes/second.jpg"), doc_at("/scan.png")
        shutil.copy2(SIMPLE_JPG, mount / "scan.png")
        sync(drive)
        assert doc_at("/scan.png") == scan
        assert doc_at("/Taxes/second.jpg") == second
        assert Document.objects.get(root_document=scan).checksum == second.checksum

    def test_deleted_file_trashes_and_reappearing_restores(
        self,
        drive,
        mount: Path,
        consumed: list,
        tmp_path: Path,
    ) -> None:
        sync(drive)
        document = doc_at("/scan.png")
        document.tags.add(Tag.objects.create(name="kept"))
        saved = tmp_path / "saved.png"
        shutil.copy2(mount / "scan.png", saved)

        (mount / "scan.png").unlink()
        counts = sync(drive)
        assert counts["deleted"] == 1
        assert not Document.objects.filter(pk=document.pk).exists()
        assert Document.global_objects.get(pk=document.pk).deleted_at is not None
        assert DocumentLocation.global_objects.get(path="/scan.png").gone_at

        shutil.copy2(saved, mount / "back again.png")
        sync(drive)
        restored = Document.objects.get(pk=document.pk)
        assert [t.name for t in restored.tags.all()] == ["kept"]
        assert doc_at("/back again.png") == restored
        location = DocumentLocation.global_objects.get(document=document)
        assert location.gone_at is None
        assert len(consumed) == 2  # not processed again

    def test_rule_change_applies_retroactively(
        self,
        drive,
        mount: Path,
        consumed,
    ) -> None:
        sync(drive)
        before = tree_state(mount)
        document = doc_at("/Taxes/notice.pdf")

        add_rule(drive, kind=PathRule.Kind.EXCLUDE, expression="Taxes/")
        request_full_resync(drive)
        counts = sync(drive)
        assert counts["excluded"] == 1
        assert not Document.objects.filter(pk=document.pk).exists()
        assert tree_state(mount) == before  # the file itself is untouched

        assert PathRule.objects.filter(drive=drive, original="Taxes/").delete()[0] == 1
        request_full_resync(drive)
        counts = sync(drive)
        assert counts["restored"] == 1, counts
        assert Document.objects.filter(pk=document.pk).exists()

    def test_ignored_file_is_removed_from_index(
        self,
        drive,
        mount: Path,
        consumed,
    ) -> None:
        sync(drive)
        location = DocumentLocation.objects.get(path="/scan.png")
        IgnoredItem.objects.create(
            drive=drive,
            external_id=location.external_id,
            path=location.path,
        )
        request_full_resync(drive)
        counts = sync(drive)
        assert counts["excluded"] == 1
        assert (mount / "scan.png").is_file()
        assert not Document.objects.filter(source_locations__path="/scan.png").exists()

    def test_document_trashed_by_user_stays_in_trash(
        self,
        drive,
        mount: Path,
        consumed,
    ) -> None:
        sync(drive)
        document = doc_at("/scan.png")
        document.delete()
        (mount / "scan.png").touch()
        request_full_resync(drive)
        counts = sync(drive)
        assert counts["trashed"] == 1
        assert not Document.objects.filter(pk=document.pk).exists()
        assert len(consumed) == 2


@pytest.mark.django_db
class TestHandlerUnits:
    @pytest.fixture
    def handler(self, paperless_dirs, drive, consumed):
        return IndexingHandler(drive)

    def item(self, path: str, external_id: str = "id-1", **kwargs) -> SourceItem:
        return SourceItem(external_id=external_id, path=path, **kwargs)

    @pytest.mark.parametrize(
        ("path", "reason"),
        [
            ("/a.pdf", None),
            ("/Sub/Dir/scan.JPG", None),
            ("/Pictures/a.pdf", "filtered"),
            ("/x/clip.mp4", "filtered"),
            ("/x/.hidden.pdf", "filtered"),
            ("/x/~$lock.docx", "filtered"),
            ("/x/data.bin", "filtered"),
        ],
    )
    def test_filter_reason(self, handler: IndexingHandler, path: str, reason) -> None:
        assert handler.filter_reason(self.item(path)) == reason

    def test_unsupported_type_included_by_rules(
        self,
        handler: IndexingHandler,
        drive,
    ) -> None:
        add_rule(drive, kind=PathRule.Kind.INCLUDE, expression="*.bin")
        assert (
            IndexingHandler(drive).filter_reason(self.item("/x/data.bin"))
            == "unsupported"
        )

    def test_ignored(self, handler: IndexingHandler, drive) -> None:
        IgnoredItem.objects.create(drive=drive, external_id="id-9", path="/a.pdf")
        assert (
            IndexingHandler(drive).filter_reason(self.item("/a.pdf", "id-9"))
            == "ignored"
        )

    def test_delete_of_unknown_file(self, handler: IndexingHandler) -> None:
        event = ChangeEvent(ChangeType.DELETED, self.item("/a.pdf"))
        assert handler.handle(event) == "skipped"

    def test_filtered_unknown_file_counts_reason(
        self,
        handler: IndexingHandler,
    ) -> None:
        event = ChangeEvent(ChangeType.CREATED, self.item("/clip.mp4"))
        assert handler.handle(event) == "filtered"

    def test_events_are_idempotent(
        self,
        handler: IndexingHandler,
        drive,
        mount: Path,
    ) -> None:
        sync(drive)
        location = DocumentLocation.objects.get(path="/scan.png")
        item = location.as_item()
        event = ChangeEvent(ChangeType.DELETED, item)
        assert handler.handle(event) == "deleted"
        assert handler.handle(event) == "skipped"
        state = list(
            DocumentLocation.global_objects.values_list("pk", "status", "document_id"),
        )
        handler.handle(event)
        assert (
            list(
                DocumentLocation.global_objects.values_list(
                    "pk",
                    "status",
                    "document_id",
                ),
            )
            == state
        )

    @pytest.mark.parametrize(
        ("location", "item", "changed"),
        [
            ({"sha256": "a"}, {"sha256": "a", "source_hash": "x"}, False),
            ({"sha256": "a"}, {"sha256": "b"}, True),
            ({"source_hash": "q"}, {"source_hash": "q", "ctag": "new"}, False),
            ({"source_hash": "q"}, {"source_hash": "r"}, True),
            ({"ctag": "c1"}, {"ctag": "c2"}, True),
            ({"size": 1}, {"size": 2}, True),
            ({"size": 1}, {"size": 1}, False),
            (
                {"modified": datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)},
                {"modified": datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)},
                True,
            ),
            ({}, {}, False),
        ],
    )
    def test_content_changed(self, location: dict, item: dict, changed: bool) -> None:  # noqa: FBT001
        loc = DocumentLocation(path="/a", **location)
        assert (
            IndexingHandler.content_changed(
                loc,
                SourceItem(external_id="e", path="/a", **item),
            )
            is changed
        )

    def test_workflow_path(self, drive) -> None:
        assert str(workflow_path(drive, "/Taxes/a.pdf")) == "/share/Taxes/a.pdf"

    def test_deleted_file_is_back_with_new_content(
        self,
        handler: IndexingHandler,
        drive,
    ) -> None:
        sync(drive)
        document = doc_at("/scan.png")
        location = DocumentLocation.objects.get(path="/scan.png")
        handler.handle(ChangeEvent(ChangeType.DELETED, location.as_item()))
        assert not Document.objects.filter(pk=document.pk).exists()
        changed = self.item("/scan.png", location.external_id, sha256="0" * 64, size=1)
        assert handler.handle(ChangeEvent(ChangeType.CREATED, changed)) == "modified"
        assert Document.objects.filter(pk=document.pk).exists()
        pending = PendingItem.objects.get(path="/scan.png")
        assert pending.kind == PendingItem.Kind.MODIFIED
        # Reported again before it was indexed: still a change
        assert handler.handle(ChangeEvent(ChangeType.CREATED, changed)) == "modified"

    def test_reused_id_of_a_deleted_file_is_a_new_file(
        self,
        handler: IndexingHandler,
        drive,
    ) -> None:
        sync(drive)
        document = doc_at("/scan.png")
        location = DocumentLocation.objects.get(path="/scan.png")
        handler.handle(ChangeEvent(ChangeType.DELETED, location.as_item()))
        other = self.item("/other.png", location.external_id, sha256="0" * 64, size=1)
        assert handler.handle(ChangeEvent(ChangeType.CREATED, other)) == "queued"
        assert not Document.objects.filter(pk=document.pk).exists()
        assert PendingItem.objects.get(path="/other.png").kind == PendingItem.Kind.NEW

    def test_borrow_copies_and_keeps_mtime(
        self,
        handler: IndexingHandler,
        drive,
        mount: Path,
    ) -> None:
        sync(drive)
        location = DocumentLocation.objects.get(path="/scan.png")
        modified = datetime.datetime(2025, 5, 6, 7, 8, tzinfo=datetime.UTC)
        item = SourceItem(
            external_id=location.external_id,
            path="/scan.png",
            modified=modified,
        )
        copy = handler.borrow(item)
        try:
            assert copy.read_bytes() == (mount / "scan.png").read_bytes()
            assert copy.stat().st_mtime == modified.timestamp()
            assert copy.suffix == ".png"
            assert copy != mount / "scan.png"
        finally:
            copy.unlink()
