"""Photo heuristic (#36): image signals and the OCR word check."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest
from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont

from sources import photos
from sources.photos import PhotoVerdict
from sources.photos import check_image
from sources.photos import image_signals
from sources.photos import is_image

if TYPE_CHECKING:
    from pathlib import Path

needs_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None,
    reason="tesseract is not installed",
)

TEXT = [
    "INVOICE number 4711 from Example Company",
    "Total amount payable within thirty days",
    "Thank you for your purchase and visit",
    "Please transfer the money to our account",
    "Customer service hours Monday to Friday",
]


def camera_exif(*, make: str = "Apple", model: str = "iPhone 15", gps: bool = False):
    exif = Image.Exif()
    if make:
        exif[0x010F] = make
    if model:
        exif[0x0110] = model
    exif.get_ifd(0x8769)[0x829A] = 0.01  # ExposureTime
    if gps:
        exif.get_ifd(0x8825)[1] = "N"  # GPSLatitudeRef
    return exif


def make_image(
    path: Path,
    *,
    size: tuple[int, int] = (2000, 1500),
    mode: str = "RGB",
    exif: Image.Exif | None = None,
    text: bool = False,
    dpi: tuple[int, int] | None = None,
) -> Path:
    """A smooth gradient (no text for OCR) plus optional printed lines."""
    image = Image.linear_gradient("L").resize(size).convert(mode)
    if text:
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=size[0] // 44)
        white = 255 if mode in ("L", "1") else "white"
        draw.rectangle(
            (size[0] // 25, size[1] // 15, size[0] - size[0] // 25, size[1] // 2),
            fill=white,
        )
        for i, line in enumerate(TEXT):
            draw.text(
                (size[0] // 20, size[1] // 10 + i * size[1] // 15),
                line,
                fill=0 if mode in ("L", "1") else "black",
                font=font,
            )
    kwargs = {}
    if exif is not None:
        kwargs["exif"] = exif
    if dpi is not None:
        kwargs["dpi"] = dpi
    image.save(path, **kwargs)
    return path


def signals_of(path: Path) -> tuple[int, list[str]]:
    with Image.open(path) as image:
        return image_signals(image)


class TestIsImage:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("/a/IMG_0001.JPG", True),
            ("/a/scan.jpeg", True),
            ("/a/scan.png", True),
            ("/a/scan.tiff", True),
            ("/a/IMG.HEIC", True),
            ("/a/doc.pdf", False),
            ("/a/notes.txt", False),
            ("/a/noext", False),
        ],
    )
    def test_suffixes(self, name: str, *, expected: bool) -> None:
        assert is_image(name) is expected


class TestSignals:
    def test_camera_photo(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "p.jpg", exif=camera_exif(gps=True))
        score, signals = signals_of(path)
        assert signals == ["camera", "exposure", "gps", "camera_ratio"]
        assert score == 5

    def test_plain_image_without_metadata(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "p.png", size=(1000, 800))
        assert signals_of(path) == (0, [])

    def test_small_camera_ratio_does_not_count(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "p.png", size=(800, 600))
        assert signals_of(path) == (0, [])

    def test_a4_scan(self, tmp_path: Path) -> None:
        path = make_image(
            tmp_path / "scan.jpg",
            size=(2480, 3508),
            mode="L",
            dpi=(300, 300),
        )
        score, signals = signals_of(path)
        assert signals == ["grayscale", "scan_dpi", "paper_ratio"]
        assert score == -4

    @pytest.mark.parametrize(
        ("make", "model"),
        [
            ("FUJITSU", "ScanSnap iX1600"),
            ("Brother", "ADS-2700W"),
            ("Canon", "Canon MF743C"),
            ("", "Microsoft Lens"),
        ],
    )
    def test_scanner_exif_counts_against_photo(
        self,
        tmp_path: Path,
        make: str,
        model: str,
    ) -> None:
        exif = Image.Exif()
        if make:
            exif[0x010F] = make
        exif[0x0110] = model
        path = make_image(tmp_path / "s.jpg", size=(2480, 3508), exif=exif)
        score, signals = signals_of(path)
        assert "scanner" in signals
        assert "camera" not in signals
        assert score < photos.SUSPECT_SCORE

    def test_scan_app_software_tag(self, tmp_path: Path) -> None:
        exif = camera_exif()
        exif[0x0131] = "Adobe Scan"
        path = make_image(tmp_path / "s.jpg", exif=exif)
        score, signals = signals_of(path)
        assert signals[0] == "scanner"
        assert score < photos.SUSPECT_SCORE

    def test_screen_dpi_is_no_scan_signal(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "p.jpg", size=(1000, 800), dpi=(72, 72))
        assert signals_of(path) == (0, [])

    def test_letter_ratio(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "l.png", size=(2550, 3300))
        assert signals_of(path) == (-1, ["paper_ratio"])


class TestCheckImage:
    def test_not_an_image_is_kept(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.jpg"
        path.write_bytes(b"not really a jpeg")
        verdict = check_image(path)
        assert verdict == PhotoVerdict(is_photo=False, signals=("unreadable",))

    def test_no_suspect_skips_ocr(self, tmp_path: Path, mocker) -> None:
        count = mocker.patch.object(photos, "count_words")
        path = make_image(tmp_path / "scan.png", size=(2480, 3508), mode="L")
        verdict = check_image(path)
        assert not verdict.is_photo
        assert verdict.words is None
        count.assert_not_called()

    def test_suspect_without_text_is_photo(self, tmp_path: Path, mocker) -> None:
        mocker.patch.object(photos, "count_words", return_value=2)
        path = make_image(tmp_path / "p.jpg", exif=camera_exif())
        verdict = check_image(path)
        assert verdict.is_photo
        assert verdict.words == 2
        assert verdict.describe() == "score 4; camera, exposure, camera_ratio; 2 words"

    def test_suspect_with_text_stays_document(self, tmp_path: Path, mocker) -> None:
        mocker.patch.object(photos, "count_words", return_value=40)
        path = make_image(tmp_path / "p.jpg", exif=camera_exif())
        assert not check_image(path).is_photo

    def test_min_words_setting(self, tmp_path: Path, mocker, settings) -> None:
        mocker.patch.object(photos, "count_words", return_value=40)
        settings.SOURCES_PHOTO_MIN_WORDS = 50
        path = make_image(tmp_path / "p.jpg", exif=camera_exif())
        assert check_image(path).is_photo

    def test_ocr_unavailable_keeps_image(self, tmp_path: Path, mocker) -> None:
        mocker.patch.object(photos, "count_words", return_value=None)
        path = make_image(tmp_path / "p.jpg", exif=camera_exif())
        verdict = check_image(path)
        assert not verdict.is_photo
        assert verdict.signals[-1] == "no_ocr"

    def test_original_is_not_changed(self, tmp_path: Path, mocker) -> None:
        mocker.patch.object(photos, "count_words", return_value=0)
        path = make_image(tmp_path / "p.jpg", exif=camera_exif())
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        check_image(path)
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


class TestCountWords:
    def test_tesseract_missing(self, tmp_path: Path, mocker) -> None:
        mocker.patch.object(photos.shutil, "which", return_value=None)
        with Image.open(make_image(tmp_path / "p.png", size=(400, 300))) as image:
            assert photos.count_words(image) is None

    def test_tesseract_fails(self, tmp_path: Path, mocker) -> None:
        mocker.patch.object(photos.shutil, "which", return_value="/usr/bin/tesseract")
        mocker.patch.object(
            photos.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "no language"),
        )
        with Image.open(make_image(tmp_path / "p.png", size=(400, 300))) as image:
            assert photos.count_words(image) is None

    def test_tesseract_timeout(self, tmp_path: Path, mocker, settings) -> None:
        settings.SOURCES_PHOTO_OCR_TIMEOUT = 5
        mocker.patch.object(photos.shutil, "which", return_value="/usr/bin/tesseract")
        run = mocker.patch.object(
            photos.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("tesseract", 5),
        )
        with Image.open(make_image(tmp_path / "p.png", size=(400, 300))) as image:
            assert photos.count_words(image) is None
        assert run.call_args.kwargs["timeout"] == 5

    def test_counts_words_only(self, tmp_path: Path, mocker, settings) -> None:
        settings.OCR_LANGUAGE = "deu+eng"
        mocker.patch.object(photos.shutil, "which", return_value="/usr/bin/tesseract")
        run = mocker.patch.object(
            photos.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [],
                0,
                "Rechnung Nr. 4711 vom 01.02.2026\n€ 12,50 ab xy Gesamt",
                "",
            ),
        )
        with Image.open(make_image(tmp_path / "p.png", size=(400, 300))) as image:
            assert photos.count_words(image) == 3  # Rechnung, vom, Gesamt
        args = run.call_args.args[0]
        assert args[2:6] == ["stdout", "-l", "deu+eng", "--psm"]


@needs_tesseract
class TestWithTesseract:
    """Acceptance criteria of #36 with real OCR."""

    @pytest.fixture(autouse=True)
    def _language(self, settings) -> None:
        settings.OCR_LANGUAGE = "eng"

    def test_photo_is_recognised(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "IMG_0001.jpg", exif=camera_exif(gps=True))
        verdict = check_image(path)
        assert verdict.is_photo, verdict
        assert verdict.words is not None
        assert verdict.words < photos.min_words()

    def test_phone_shot_of_receipt_stays_document(self, tmp_path: Path) -> None:
        path = make_image(tmp_path / "receipt.jpg", exif=camera_exif(), text=True)
        verdict = check_image(path)
        assert not verdict.is_photo, verdict
        assert verdict.words >= photos.min_words()

    def test_scan_without_camera_exif_with_text(self, tmp_path: Path) -> None:
        path = make_image(
            tmp_path / "scan.jpg",
            size=(2480, 3508),
            mode="L",
            text=True,
            dpi=(300, 300),
        )
        verdict = check_image(path)
        assert not verdict.is_photo
        assert verdict.words is None  # not even a suspect, no OCR needed
