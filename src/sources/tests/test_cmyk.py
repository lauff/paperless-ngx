"""CMYK images are indexed from a temporary RGB copy (#158)."""

from __future__ import annotations

import hashlib
import itertools
import struct
from typing import TYPE_CHECKING

import pikepdf
import pytest
from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont

from documents.models import Document
from paperless.parsers.tesseract import RasterisedDocumentParser
from sources.cmyk import rgb_working_copy
from sources.tests.test_consumer import borrow
from sources.tests.test_consumer import consume
from sources.tests.test_consumer import drive  # noqa: F401
from sources.tests.test_consumer import spec_for

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from paperless_testing.dirs import PaperlessDirs

RED = (0, 255, 255, 0)
BLACK = (0, 0, 0, 255)
WHITE = (0, 0, 0, 0)

TEXT = "Bakery invoice"


def make_image(size: tuple[int, int] = (1200, 600)) -> Image.Image:
    """White page with a text line and a red block in the lower right corner."""
    image = Image.new("CMYK", size, WHITE)
    draw = ImageDraw.Draw(image)
    draw.text((80, 80), TEXT, fill=BLACK, font=ImageFont.load_default(100))
    width, height = size
    draw.rectangle((width - 300, height - 200, width, height), fill=RED)
    return image


def cmyk_profile() -> bytes:
    """
    A minimal CMYK ICC profile with wrong inks: everything colored comes out
    green, so a test can tell whether the profile was used.
    """
    identity = bytes(range(256))
    lut = b"mft1" + bytes(4) + bytes([4, 3, 2, 0])
    lut += struct.pack(">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 65536)
    lut += identity * 4
    for cyan, magenta, yellow, black in itertools.product((0, 1), repeat=4):
        if black:
            lut += bytes([0, 128, 128])
        elif cyan or magenta or yellow:
            lut += bytes([128, 58, 178])
        else:
            lut += bytes([255, 128, 128])
    lut += identity * 3
    lut += bytes(-len(lut) % 4)
    tags = struct.pack(">I", 1) + b"A2B0" + struct.pack(">II", 144, len(lut))
    header = struct.pack(">I", 144 + len(lut)) + bytes(4) + bytes([2, 0x40, 0, 0])
    header += b"prtrCMYKLab " + bytes(12) + b"acsp" + bytes(28)
    header += struct.pack(">3i", 63190, 65536, 54061)
    return header.ljust(128, b"\0") + tags + lut


def is_red(pixel: tuple[int, ...]) -> bool:
    return pixel[0] > 180 and pixel[1] < 90 and pixel[2] < 90


def is_green(pixel: tuple[int, ...]) -> bool:
    return pixel[1] > 100 and pixel[0] < 60 and pixel[2] < 60


def is_white(pixel: tuple[int, ...]) -> bool:
    return min(pixel) > 240


def assert_colors(path: Path) -> None:
    with Image.open(path) as im:
        rgb = im.convert("RGB")
    assert is_white(rgb.getpixel((5, 5)))
    assert is_red(rgb.getpixel((rgb.width - 10, rgb.height - 10)))


@pytest.fixture
def parser(db: None) -> Iterator[RasterisedDocumentParser]:
    with RasterisedDocumentParser() as parser:
        yield parser


class TestRgbWorkingCopy:
    @pytest.mark.parametrize("mode", ["RGB", "L", "1"])
    def test_other_modes_are_not_copied(self, tmp_path: Path, mode: str) -> None:
        path = tmp_path / "image.png"
        Image.new(mode, (10, 10)).save(path)

        assert rgb_working_copy(path, tmp_path) == path
        assert list(tmp_path.iterdir()) == [path]

    @pytest.mark.parametrize("suffix", ["jpg", "tif"])
    def test_colors_and_dpi(self, tmp_path: Path, suffix: str) -> None:
        path = tmp_path / f"image.{suffix}"
        make_image().save(path, dpi=(200, 200))
        before = path.read_bytes()
        scratch = tmp_path / "scratch"
        scratch.mkdir()

        copy = rgb_working_copy(path, scratch)

        assert copy.parent == scratch
        with Image.open(copy) as im:
            assert im.mode == "RGB"
            assert im.size == (1200, 600)
            assert round(im.info["dpi"][0]) == 200
        assert_colors(copy)
        assert path.read_bytes() == before

    def test_jpeg_without_adobe_marker(self, tmp_path: Path) -> None:
        """Stored inverted like the others, only without the marker saying so."""
        path = tmp_path / "image.jpg"
        make_image().save(path)
        data = path.read_bytes()
        start = data.index(b"\xff\xee")
        length = int.from_bytes(data[start + 2 : start + 4], "big")
        path.write_bytes(data[:start] + data[start + 2 + length :])
        with Image.open(path) as im:
            assert "adobe" not in im.info

        assert_colors(rgb_working_copy(path, tmp_path))

    @pytest.mark.parametrize("suffix", ["jpg", "tif"])
    def test_embedded_profile_is_used_and_not_kept(
        self,
        tmp_path: Path,
        suffix: str,
    ) -> None:
        path = tmp_path / f"image.{suffix}"
        make_image().save(path, icc_profile=cmyk_profile())

        with Image.open(rgb_working_copy(path, tmp_path)) as im:
            assert "icc_profile" not in im.info
            assert is_white(im.getpixel((5, 5)))
            assert is_green(im.getpixel((1190, 590)))

    @pytest.mark.parametrize("suffix", ["jpg", "tif"])
    def test_broken_profile_is_ignored(
        self,
        tmp_path: Path,
        suffix: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        path = tmp_path / f"image.{suffix}"
        make_image().save(path, icc_profile=b"not a profile")

        assert_colors(rgb_working_copy(path, tmp_path))
        assert "Ignoring unusable ICC profile" in caplog.text

    @pytest.mark.parametrize("suffix", ["jpg", "tif"])
    def test_orientation_is_applied_once(self, tmp_path: Path, suffix: str) -> None:
        path = tmp_path / f"image.{suffix}"
        exif = Image.Exif()
        exif[0x0112] = 6  # shown rotated by 90 degrees clockwise
        make_image().transpose(Image.Transpose.ROTATE_90).save(path, exif=exif)

        copy = rgb_working_copy(path, tmp_path)

        with Image.open(copy) as im:
            assert im.size == (1200, 600)
            assert 0x0112 not in im.getexif()
        assert_colors(copy)

    def test_all_tiff_pages_are_kept(self, tmp_path: Path) -> None:
        path = tmp_path / "image.tif"
        pages = [Image.new("L", (30, 30), 7), make_image((400, 300))]
        make_image().save(path, save_all=True, append_images=pages)

        with Image.open(rgb_working_copy(path, tmp_path)) as im:
            found = []
            for index in range(im.n_frames):
                im.seek(index)
                found.append((im.mode, im.size))
        assert found == [
            ("RGB", (1200, 600)),
            ("L", (30, 30)),
            ("RGB", (400, 300)),
        ]


class TestParser:
    @pytest.mark.parametrize(
        ("suffix", "mime_type"),
        [("jpg", "image/jpeg"), ("tif", "image/tiff")],
    )
    @pytest.mark.parametrize("mode", ["auto", "off"])
    def test_archive_and_thumbnail(
        self,
        tmp_path: Path,
        parser: RasterisedDocumentParser,
        suffix: str,
        mime_type: str,
        mode: str,
    ) -> None:
        path = tmp_path / f"image.{suffix}"
        make_image().save(path, dpi=(200, 200))
        parser.settings.mode = mode

        parser.parse(path, mime_type)

        assert parser.text == (TEXT if mode == "auto" else "")
        assert parser.archive_path is not None
        with pikepdf.open(parser.archive_path) as pdf:
            assert b"DeviceCMYK" not in b"".join(
                str(image.obj.get("/ColorSpace")).encode()
                for page in pdf.pages
                for image in map(pikepdf.PdfImage, page.images.values())
            )
        assert_colors(parser.get_thumbnail(path, mime_type))

    def test_thumbnail_without_archive(
        self,
        tmp_path: Path,
        parser: RasterisedDocumentParser,
    ) -> None:
        path = tmp_path / "image.jpg"
        make_image().save(path, icc_profile=cmyk_profile())

        with Image.open(parser.get_thumbnail(path, "image/jpeg")) as im:
            rgb = im.convert("RGB")
        assert is_green(rgb.getpixel((rgb.width - 10, rgb.height - 10)))


@pytest.mark.django_db
def test_index_only_document_keeps_its_original(
    tmp_path: Path,
    paperless_dirs: PaperlessDirs,
    drive,  # noqa: F811
) -> None:
    original = tmp_path / "source" / "Bäckerei.jpg"
    original.parent.mkdir()
    make_image().save(original, dpi=(200, 200))
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    mtime = original.stat().st_mtime_ns

    consume(
        borrow(original, paperless_dirs.scratch_dir),
        spec_for(drive, "/Bäckerei.jpg"),
    )

    document = Document.objects.get()
    assert document.content == TEXT
    assert document.checksum == digest
    assert document.mime_type == "image/jpeg"
    assert document.has_archive_version
    assert_colors(document.thumbnail_path)
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert original.stat().st_mtime_ns == mtime
