"""Photo heuristic in the indexing handler (#36), end to end with a local folder."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from documents.models import Document
from sources import photos
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.adapters import SourceItem
from sources.indexer import IndexingHandler
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PhotoCheckExemption
from sources.models import SourceAccount
from sources.services import create_drive
from sources.services import reinclude
from sources.tests.test_indexer import SIMPLE_PNG
from sources.tests.test_indexer import consumed  # noqa: F401 - fixture
from sources.tests.test_indexer import doc_at
from sources.tests.test_indexer import no_source_writes  # noqa: F401 - fixture
from sources.tests.test_indexer import sync
from sources.tests.test_indexer import tree_state
from sources.tests.test_photos import camera_exif
from sources.tests.test_photos import make_image

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def share(tmp_path: Path, simple_digital_pdf_file: Path) -> Path:
    root = tmp_path / "share"
    (root / "Docs").mkdir(parents=True)
    shutil.copy2(simple_digital_pdf_file, root / "Docs" / "letter.pdf")
    shutil.copy2(SIMPLE_PNG, root / "Docs" / "scan.png")
    make_image(root / "Docs" / "IMG_0001.jpg", exif=camera_exif(gps=True))
    return root


@pytest.fixture
def photo_verdict(mocker):
    """Image signals only, no OCR (fast and deterministic): a suspect is a photo."""

    def fake(path: Path) -> photos.PhotoVerdict:
        with Image.open(path) as image:
            score, signals = photos.image_signals(image)
        return photos.PhotoVerdict(
            score >= photos.SUSPECT_SCORE,
            score,
            tuple(signals),
            0,
        )

    return mocker.patch("sources.indexer.check_image", side_effect=fake)


def make_share_drive(share: Path, *, enabled: bool = True):
    account = SourceAccount.objects.create(adapter_type="local", name="NAS")
    drive = create_drive(
        account,
        external_id=str(share),
        name="Share",
        short_name="share",
    )
    drive.photo_heuristic = enabled
    drive.save(update_fields=["photo_heuristic"])
    return drive


def borrowed_files(paperless_dirs) -> list[Path]:
    from sources import conf
    from sources.access import BORROWED_DIR

    base = conf.tmp_dir() / BORROWED_DIR
    return [p for p in base.rglob("*") if p.is_file()] if base.exists() else []


@pytest.mark.django_db
@pytest.mark.usefixtures("paperless_dirs", "no_source_writes")
class TestPhotoHeuristicSync:
    def test_off_by_default(
        self,
        share: Path,
        consumed: list,  # noqa: F811
        photo_verdict,
    ) -> None:
        account = SourceAccount.objects.create(adapter_type="local", name="NAS")
        drive = create_drive(account, external_id=str(share), name="S", short_name="s")
        assert drive.photo_heuristic is False
        counts = sync(drive)
        assert counts["queued"] == 3
        assert counts.get("heuristic", 0) == 0
        photo_verdict.assert_not_called()
        assert not IgnoredItem.objects.exists()

    def test_photo_is_ignored_documents_are_indexed(
        self,
        paperless_dirs,
        share: Path,
        consumed: list,  # noqa: F811
        photo_verdict,
    ) -> None:
        drive = make_share_drive(share)
        before = tree_state(share)

        counts = sync(drive)

        # The photo is queued like any new file; the backlog feeder checks
        # the downloaded copy and puts it on the ignore list (#35).
        assert counts["queued"] == 3
        # Only images are checked, the PDF never.
        assert photo_verdict.call_count == 2
        item = IgnoredItem.objects.get()
        assert (item.path, item.reason) == (
            "/Docs/IMG_0001.jpg",
            IgnoredItem.Reason.HEURISTIC,
        )
        assert sorted(DocumentLocation.objects.values_list("path", flat=True)) == [
            "/Docs/letter.pdf",
            "/Docs/scan.png",
        ]
        assert Document.objects.count() == 2
        # The source is untouched and no borrowed copy is left behind.
        assert tree_state(share) == before
        assert borrowed_files(paperless_dirs) == []

    def test_ignored_photo_is_not_downloaded_again(
        self,
        share: Path,
        consumed: list,  # noqa: F811
        photo_verdict,
        mocker,
    ) -> None:
        drive = make_share_drive(share)
        sync(drive)
        borrow = mocker.spy(IndexingHandler, "borrow")
        from sources.sync import request_full_resync

        request_full_resync(drive)
        counts = sync(drive)
        assert counts["ignored"] == 1
        assert borrow.call_count == 0

    def test_reincluded_photo_is_indexed(
        self,
        share: Path,
        consumed: list,  # noqa: F811
        photo_verdict,
    ) -> None:
        drive = make_share_drive(share)
        sync(drive)
        from sources.sync import request_full_resync

        reinclude(IgnoredItem.objects.get())
        request_full_resync(drive)
        counts = sync(drive)

        assert counts["queued"] == 1
        assert counts.get("heuristic", 0) == 0
        assert not IgnoredItem.objects.exists()
        assert PhotoCheckExemption.objects.filter(drive=drive).count() == 1
        assert doc_at("/Docs/IMG_0001.jpg") is not None

    def test_already_indexed_photo_is_kept_when_enabled_later(
        self,
        share: Path,
        consumed: list,  # noqa: F811
        photo_verdict,
    ) -> None:
        drive = make_share_drive(share, enabled=False)
        sync(drive)
        drive.photo_heuristic = True
        drive.save()
        from sources.sync import request_full_resync

        request_full_resync(drive)
        counts = sync(drive)

        assert counts["unchanged"] == 3
        assert not IgnoredItem.objects.exists()
        photo_verdict.assert_not_called()

    def test_moved_photo_is_not_checked(
        self,
        share: Path,
        consumed: list,  # noqa: F811
        photo_verdict,
        tmp_path: Path,
    ) -> None:
        """A file that is already indexed keeps its document (#188)."""
        drive = make_share_drive(share, enabled=False)
        sync(drive)
        document = doc_at("/Docs/IMG_0001.jpg")
        other_root = tmp_path / "other"
        other_root.mkdir()
        shutil.move(share / "Docs" / "IMG_0001.jpg", other_root / "same.jpg")
        other = create_drive(
            SourceAccount.objects.create(adapter_type="local", name="Other"),
            external_id=str(other_root),
            name="Other",
            short_name="other",
        )
        other.photo_heuristic = True
        other.save()

        sync(other)

        photo_verdict.assert_not_called()
        assert not IgnoredItem.objects.exists()
        assert doc_at("/same.jpg") == document

    def test_photo_with_text_is_indexed(
        self,
        share: Path,
        consumed: list,  # noqa: F811
        mocker,
    ) -> None:
        mocker.patch.object(photos, "count_words", return_value=80)
        drive = make_share_drive(share)
        counts = sync(drive)
        assert counts["queued"] == 3
        assert not IgnoredItem.objects.exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("paperless_dirs")
class TestHandlerUnits:
    @pytest.fixture
    def drive(self, share: Path):
        return make_share_drive(share)

    @pytest.fixture
    def dispatched(self) -> list:
        return []

    @pytest.fixture
    def handler(self, drive, dispatched: list) -> IndexingHandler:
        return IndexingHandler(
            drive,
            dispatch=lambda doc, overrides: dispatched.append(doc),
        )

    @staticmethod
    def feed(handler: IndexingHandler, external_id: str = "id-1") -> None:
        """What the backlog feeder does with the queued file (#35)."""
        from sources.models import PendingItem

        handler.consume_pending(
            PendingItem.objects.get(drive=handler.drive, key=external_id),
        )

    def event(self, path: str, external_id: str = "id-1") -> ChangeEvent:
        return ChangeEvent(
            ChangeType.CREATED,
            SourceItem(external_id=external_id, path=path),
        )

    def test_check_failure_removes_borrowed_copy(
        self,
        paperless_dirs,
        handler: IndexingHandler,
        mocker,
    ) -> None:
        mocker.patch(
            "sources.indexer.check_image",
            side_effect=RuntimeError("boom"),
        )
        assert handler.handle(self.event("/Docs/IMG_0001.jpg")) == "queued"
        with pytest.raises(RuntimeError):
            self.feed(handler)
        assert borrowed_files(paperless_dirs) == []
        assert not IgnoredItem.objects.exists()

    def test_photo_copy_is_removed(
        self,
        paperless_dirs,
        handler: IndexingHandler,
        dispatched: list,
        mocker,
    ) -> None:
        mocker.patch(
            "sources.indexer.check_image",
            return_value=photos.PhotoVerdict(
                is_photo=True,
                score=4,
                signals=("camera",),
                words=0,
            ),
        )
        assert handler.handle(self.event("/Docs/IMG_0001.jpg")) == "queued"
        self.feed(handler)
        assert dispatched == []
        from sources.models import PendingItem

        assert not PendingItem.objects.exists()
        assert borrowed_files(paperless_dirs) == []
        assert "id-1" in handler.ignored
        # Same file again in this run: filtered before download.
        assert handler.handle(self.event("/Docs/IMG_0001.jpg")) == "ignored"

    def test_document_copy_is_handed_to_consumer(
        self,
        handler: IndexingHandler,
        dispatched: list,
        mocker,
    ) -> None:
        mocker.patch(
            "sources.indexer.check_image",
            return_value=photos.PhotoVerdict(is_photo=False),
        )
        borrow = mocker.spy(handler, "borrow")
        assert handler.handle(self.event("/Docs/scan.png")) == "queued"
        assert borrow.call_count == 0  # the sync run downloads nothing
        self.feed(handler)
        assert borrow.call_count == 1  # downloaded once, not twice
        assert len(dispatched) == 1
        assert dispatched[0].original_file.exists()

    def test_item_without_external_id_is_not_checked(
        self,
        handler: IndexingHandler,
        dispatched: list,
        mocker,
    ) -> None:
        check = mocker.patch("sources.indexer.check_image")
        assert handler.handle(self.event("/Docs/IMG_0001.jpg", "")) == "queued"
        check.assert_not_called()

    def test_exempt_item_is_not_checked(
        self,
        drive,
        dispatched: list,
        mocker,
    ) -> None:
        PhotoCheckExemption.objects.create(drive=drive, external_id="id-1")
        handler = IndexingHandler(
            drive,
            dispatch=lambda doc, overrides: dispatched.append(doc),
        )
        check = mocker.patch("sources.indexer.check_image")
        assert handler.handle(self.event("/Docs/IMG_0001.jpg")) == "queued"
        check.assert_not_called()

    def test_exemptions_follow_the_drive(self, drive) -> None:
        PhotoCheckExemption.objects.create(drive=drive, external_id="id-1")
        drive.delete()
        assert not PhotoCheckExemption.objects.exists()
