"""Optional heuristic that recognises photos among images in a source (#36).

Scans also come as JPG/PNG, so images are indexed by default. Photos are
meant to be kept out with path rules; this heuristic catches the ones that
still sit in document folders. It is off by default and enabled per drive
(``SourceDrive.photo_heuristic``).

The check runs on the temporary copy that would be handed to the consumer,
never on the file in the source. It is deliberately conservative:

1. **Image signals** (cheap, from the file header) give a score. Camera EXIF
   (make/model, exposure, GPS) and typical camera aspect ratios count for a
   photo; scanner software, scan resolutions, grayscale/bilevel images and
   paper aspect ratios (ISO A series, Letter, Legal) count against it.
2. Only when the score marks the image as a **photo suspect**, a quick OCR
   pass counts words. A phone shot of a receipt or letter has camera EXIF
   too, but it has text, so it stays a document.

Anything that cannot be decided (unreadable image, OCR not available or
failing) is treated as a document: when in doubt, index.
"""

from __future__ import annotations

import io
import logging
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings

if TYPE_CHECKING:
    from typing import BinaryIO

logger = logging.getLogger("paperless.sources.photos")

#: File types the heuristic looks at; everything else is never a "photo".
IMAGE_SUFFIXES = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".jpe",
        ".png",
        ".tif",
        ".tiff",
        ".webp",
        ".heic",
        ".heif",
        ".bmp",
        ".gif",
    },
)

#: Score at which an image is a photo suspect and the OCR check runs.
SUSPECT_SCORE = 2

# EXIF tags (TIFF/EXIF specification).
_MAKE = 0x010F
_MODEL = 0x0110
_SOFTWARE = 0x0131
_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_EXPOSURE_TAGS = (
    0x829A,  # ExposureTime
    0x829D,  # FNumber
    0x8827,  # ISOSpeedRatings
    0x920A,  # FocalLength
    0xA434,  # LensModel
)

#: Make/model/software values that point to a scanner or a scan app.
_SCANNER_HINTS = re.compile(
    r"scan|vuescan|naps2|sane|twain|lens|docuscan|fujitsu|brother|"
    r"ricoh|kyocera|xerox|konica|sharp mx|canon mf|imagerunner|epson (wf|et|ds)",
    re.IGNORECASE,
)

#: Aspect ratios (long side / short side) of paper and of camera sensors.
_PAPER_RATIOS = (2**0.5, 11 / 8.5, 14 / 8.5)
_CAMERA_RATIOS = (4 / 3, 3 / 2, 16 / 9)
_RATIO_TOLERANCE = 0.02

#: A camera picture has a few megapixels at least.
_CAMERA_MIN_PIXELS = 2_000_000

#: Longest side of the image handed to the OCR check.
_OCR_MAX_SIDE = 2000

_WORD = re.compile(r"[^\W\d_]{3,}")


@dataclass(frozen=True)
class PhotoVerdict:
    """Result of :func:`check_image`. ``signals`` explain the score."""

    is_photo: bool
    score: int = 0
    signals: tuple[str, ...] = field(default_factory=tuple)
    words: int | None = None

    def describe(self) -> str:
        parts = [f"score {self.score}"]
        if self.signals:
            parts.append(", ".join(self.signals))
        if self.words is not None:
            parts.append(f"{self.words} words")
        return "; ".join(parts)


def is_image(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_SUFFIXES


def min_words() -> int:
    """Words the OCR check must find for a photo suspect to stay a document."""
    return max(0, int(getattr(settings, "SOURCES_PHOTO_MIN_WORDS", 15)))


def ocr_timeout() -> int:
    return max(1, int(getattr(settings, "SOURCES_PHOTO_OCR_TIMEOUT", 60)))


def _register_heif() -> None:
    try:
        from pillow_heif import register_heif_opener
    except ImportError:  # pragma: no cover - optional dependency
        return
    register_heif_opener()


def _close(value: float, targets: tuple[float, ...]) -> bool:
    return any(abs(value - t) / t <= _RATIO_TOLERANCE for t in targets)


def image_signals(image) -> tuple[int, list[str]]:
    """Score and signals of an opened PIL image. Positive = photo-like."""
    score = 0
    signals: list[str] = []
    exif = image.getexif()

    make = str(exif.get(_MAKE, "") or "").strip()
    model = str(exif.get(_MODEL, "") or "").strip()
    software = str(exif.get(_SOFTWARE, "") or "").strip()
    device = " ".join(part for part in (make, model, software) if part)
    scanner = bool(device) and bool(_SCANNER_HINTS.search(device))
    if scanner:
        score -= 3
        signals.append("scanner")
    elif make or model:
        score += 2
        signals.append("camera")

    try:
        exif_ifd = exif.get_ifd(_EXIF_IFD)
    except Exception:  # pragma: no cover - broken EXIF
        exif_ifd = {}
    if any(exif_ifd.get(tag) for tag in _EXPOSURE_TAGS):
        score += 1
        signals.append("exposure")
    try:
        gps = exif.get_ifd(_GPS_IFD)
    except Exception:  # pragma: no cover - broken EXIF
        gps = {}
    if gps:
        score += 1
        signals.append("gps")

    if image.mode in ("1", "L", "LA", "I;16"):
        score -= 2
        signals.append("grayscale")

    dpi = image.info.get("dpi")
    if dpi:
        try:
            x, y = (round(float(v)) for v in dpi[:2])
        except (TypeError, ValueError):
            x = y = 0
        if x == y and x >= 150:
            score -= 1
            signals.append("scan_dpi")

    width, height = image.size
    if width and height:
        ratio = max(width, height) / min(width, height)
        if _close(ratio, _PAPER_RATIOS):
            score -= 1
            signals.append("paper_ratio")
        elif _close(ratio, _CAMERA_RATIOS) and width * height >= _CAMERA_MIN_PIXELS:
            score += 1
            signals.append("camera_ratio")
    return score, signals


def count_words(image) -> int | None:
    """Words found by a quick Tesseract pass, ``None`` if OCR is unavailable."""
    binary = shutil.which("tesseract")
    if binary is None:
        logger.warning("Photo check: tesseract not found, keeping the image")
        return None
    from PIL import ImageOps

    gray = ImageOps.exif_transpose(image).convert("L")
    gray.thumbnail((_OCR_MAX_SIDE, _OCR_MAX_SIDE))
    language = getattr(settings, "OCR_LANGUAGE", "") or "eng"
    with tempfile.TemporaryDirectory(prefix="photo-check-") as tmp:
        sample = Path(tmp) / "sample.png"
        gray.save(sample)
        try:
            result = subprocess.run(
                [binary, str(sample), "stdout", "-l", language, "--psm", "3"],
                capture_output=True,
                text=True,
                timeout=ocr_timeout(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(f"Photo check: OCR failed ({exc}), keeping the image")
            return None
    if result.returncode != 0:
        logger.warning(
            "Photo check: OCR failed "
            f"({result.stderr.strip()[:200]}), keeping the image",
        )
        return None
    return len(_WORD.findall(result.stdout))


def words_in(text: str | None) -> int:
    """Words in the text of a document, counted like those of the OCR check."""
    return len(_WORD.findall(text or ""))


#: How much of a file is read to get at its camera data, step by step. They are
#: at the start of a JPEG; other formats may need the whole file.
_HEADER_STEPS = (256 * 1024, 2 * 1024 * 1024, 100 * 1024 * 1024)
#: Formats without camera data.
_WITHOUT_EXIF = frozenset({".gif", ".bmp"})


class UnreadableImage(Exception):
    pass


def signals_of_stream(name: str, stream: BinaryIO) -> tuple[int, list[str]]:
    """:func:`image_signals` of an image, reading only as much as needed."""
    from PIL import Image

    if Path(name).suffix.lower() in _WITHOUT_EXIF:
        return 0, []
    _register_heif()
    data = b""
    error: Exception | None = None
    for limit in _HEADER_STEPS:
        complete = False
        while len(data) < limit:
            chunk = stream.read(limit - len(data))
            if not chunk:
                complete = True
                break
            data += chunk
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.format == "PNG" and "Raw profile type exif" not in image.info:
                    # Pillow would decode the whole image to look for more
                    image.info.setdefault("exif", b"")
                return image_signals(image)
        except Exception as exc:  # incomplete or broken
            error = exc
        if complete:
            break
    msg = f"{type(error).__name__}: {error}"
    raise UnreadableImage(msg) from error


def check_image(path: Path) -> PhotoVerdict:
    """Decide whether the image at ``path`` (a temporary copy) is a photo."""
    from PIL import Image

    _register_heif()
    try:
        with Image.open(path) as image:
            image.load()
            score, signals = image_signals(image)
            if score < SUSPECT_SCORE:
                return PhotoVerdict(is_photo=False, score=score, signals=tuple(signals))
            words = count_words(image)
    except Exception as exc:
        logger.debug(f"Photo check: cannot read {path.name}: {exc}")
        return PhotoVerdict(is_photo=False, signals=("unreadable",))
    if words is None:
        return PhotoVerdict(is_photo=False, score=score, signals=(*signals, "no_ocr"))
    return PhotoVerdict(
        is_photo=words < min_words(),
        score=score,
        signals=tuple(signals),
        words=words,
    )
