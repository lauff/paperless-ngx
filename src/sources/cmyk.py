"""
RGB working copies of CMYK images.

OCRmyPDF rejects CMYK images: it looks for the ICC profile under a key Pillow does
not use, so even images with an embedded profile are "not usable" (#158). The
parser therefore works on a temporary RGB copy. The source image is only read.
"""

from __future__ import annotations

import io
import logging
from typing import TYPE_CHECKING
from typing import Any

from PIL import Image
from PIL import ImageCms
from PIL import ImageOps
from PIL import ImageSequence

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger("paperless.sources.cmyk")


def _to_rgb(frame: Image.Image) -> Image.Image:
    """
    Converts a CMYK frame to sRGB with its embedded profile, or without color
    management when there is none or it is unusable. Other modes stay as they are.
    """
    # The Exif data is not carried over, so apply the orientation. Load first:
    # Pillow already orients TIFFs while loading.
    frame.load()
    icc_profile = frame.info.get("icc_profile")
    image = ImageOps.exif_transpose(frame)
    if image.mode != "CMYK":
        return image.copy()

    rgb: Image.Image | None = None
    if icc_profile:
        try:
            rgb = ImageCms.profileToProfile(
                image,
                io.BytesIO(icc_profile),
                ImageCms.createProfile("sRGB"),
                outputMode="RGB",
            )
        except ImageCms.PyCMSError as e:
            logger.warning("Ignoring unusable ICC profile of a CMYK image: %s", e)
    if rgb is None:
        rgb = image.convert("RGB")
    # Writers would otherwise embed the CMYK profile in the RGB copy
    rgb.info.pop("icc_profile", None)
    return rgb


def rgb_working_copy(image_path: Path, temp_dir: Path) -> Path:
    """
    Returns the path of an RGB copy in temp_dir if the image is CMYK, else
    image_path itself.

    Pillow treats every CMYK JPEG as stored inverted (the Adobe convention, which
    browsers follow too), so the copy has the colors a viewer shows. All frames
    and the DPI are kept.
    """
    # A file object instead of the path keeps Pillow from memory-mapping the file,
    # which scrambles uncompressed CMYK TIFFs that are stored rotated
    with image_path.open("rb") as file, Image.open(file) as im:
        if im.mode != "CMYK":
            return image_path
        save_kwargs: dict[str, Any] = {}
        if "dpi" in im.info:
            save_kwargs["dpi"] = im.info["dpi"]
        is_jpeg = im.format == "JPEG"
        frames = [_to_rgb(frame) for frame in ImageSequence.Iterator(im)]

    if is_jpeg:
        # Lossless would multiply the size of the archive PDF
        target = temp_dir / "image-rgb.jpg"
        save_kwargs |= {"format": "JPEG", "quality": 95, "subsampling": 0}
    else:
        target = temp_dir / "image-rgb.tif"
        save_kwargs |= {"format": "TIFF", "compression": "tiff_adobe_deflate"}
        if len(frames) > 1:
            save_kwargs |= {"save_all": True, "append_images": frames[1:]}
    logger.debug("Using an RGB copy of the CMYK image %s", image_path)
    frames[0].save(target, **save_kwargs)
    return target
