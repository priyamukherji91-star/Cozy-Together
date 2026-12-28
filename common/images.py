# common/images.py
# -*- coding: utf-8 -*-
"""Opening pictures people upload, without trusting them.

A file's size says nothing about how big it unpacks: a 500 KB PNG can decode to
500 MB. So the dimensions are checked from the header before any pixels are
decoded. JPEGs may be larger because they can be decoded already scaled down.
"""
from __future__ import annotations

import io
import threading
from pathlib import Path
from typing import Union

from PIL import Image, ImageOps

MAX_PIXELS = 25_000_000
MAX_JPEG_PIXELS = 64_000_000     # a 50-megapixel phone photo fits

# One big decode at a time, however many people upload at once.
DECODE_LOCK = threading.Lock()


class ImageTooLarge(ValueError):
    """The picture has more pixels than is safe to unpack."""


def open_upright(source: Union[bytes, str, Path], edge: int) -> Image.Image:
    """Decode a picture the right way up.

    `edge` is the largest size the caller needs. A phone stores most photos
    sideways with a tag saying which way is up, and re-encoding drops the tag,
    so the turn has to happen here.
    """
    try:
        img = Image.open(io.BytesIO(source) if isinstance(source, bytes) else source)
    except Image.DecompressionBombError as exc:
        raise ImageTooLarge(str(exc)) from exc

    jpeg = img.format in ("JPEG", "MPO")
    if img.width * img.height > (MAX_JPEG_PIXELS if jpeg else MAX_PIXELS):
        raise ImageTooLarge(f"{img.width}x{img.height}")
    if jpeg:
        img.draft("RGB", (edge * 2, edge * 2))
    img.load()
    return ImageOps.exif_transpose(img)
