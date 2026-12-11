"""What the microscope wrote into its images: the pixel size, the stage position and the field.

An EVOS or Gen5 export is a PNG with an OME-XML text chunk named "OME": its Pixels element carries
PhysicalSizeX, the µm per pixel, and each Plane its stage position; the WellSample index is the
field. The pixel size is the image folder's scale; the positions are kept with the analysis for
when fields are laid out on the slide.
"""

from __future__ import annotations

import struct
import zlib
from functools import lru_cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
IMAGE_SUFFIXES = (".png", ".tif", ".tiff")


def png_text(path: str | Path, key: str = "OME") -> str | None:
    """The text of a PNG's tEXt, zTXt or iTXt chunk named KEY, read from the header before the image data."""
    try:
        with open(path, "rb") as handle:
            if handle.read(8) != PNG_SIGNATURE:
                return None
            while True:
                head = handle.read(8)
                if len(head) < 8:
                    return None
                length, kind = struct.unpack(">I", head[:4])[0], head[4:8]
                if kind == b"IDAT" or kind == b"IEND":
                    return None
                body = handle.read(length)
                handle.seek(4, 1)                                   # the chunk's CRC
                if kind not in (b"tEXt", b"zTXt", b"iTXt"):
                    continue
                name, _, rest = body.partition(b"\0")
                if name.decode("latin-1", "replace") != key:
                    continue
                if kind == b"tEXt":
                    return rest.decode("latin-1", "replace")
                if kind == b"zTXt":
                    return zlib.decompress(rest[1:]).decode("latin-1", "replace")
                compressed = rest[:1] == b"\1"
                text = rest[2:].split(b"\0", 2)[-1]                 # past the language and the translated key
                return (zlib.decompress(text) if compressed else text).decode("utf-8", "replace")
    except (OSError, zlib.error, struct.error):
        return None


def read_ome(path: str | Path) -> dict[str, Any] | None:
    """The OME metadata of one image, in plain words: pixel_size_um, size (px), position_um (the stage's
    x, y, z), field, well, exposure_s and taken_at; None when the image carries no OME-XML."""
    text = png_text(path)
    if not text:
        return None
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None
    found: dict[str, Any] = {}
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "Pixels":
            found["pixel_size_um"] = _float(element.get("PhysicalSizeX"))
            found["pixel_size_y_um"] = _float(element.get("PhysicalSizeY"))
            found["size"] = [_int(element.get("SizeX")), _int(element.get("SizeY"))]
        elif tag == "Plane":
            found["position_um"] = [_float(element.get("PositionX")), _float(element.get("PositionY")),
                                    _float(element.get("PositionZ"))]
            found["exposure_s"] = _float(element.get("ExposureTime"))
        elif tag == "WellSample":
            found["field"] = _int(element.get("Index"))
        elif tag == "Well":
            found["well"] = str(element.get("ID") or "").removeprefix("Well:") or None
        elif tag == "CreationDate":
            found["taken_at"] = (element.text or "").strip() or None
    return found or None


def folder_metadata(folder: str | Path) -> dict[str, Any]:
    """The metadata of an image folder: pixel_size_um, the one its images agree on, and images, each
    image's own by file name; read once per version of the folder, empty when no image carries any."""
    root = Path(folder)
    try:
        return dict(_folder_metadata(str(root), root.stat().st_mtime_ns))
    except OSError:
        return {}


@lru_cache(maxsize=256)
def _folder_metadata(path: str, _mtime_ns: int) -> dict[str, Any]:
    root = Path(path)
    images: dict[str, dict[str, Any]] = {}
    for file in sorted(item for item in root.iterdir() if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES):
        found = read_ome(file)
        if found:
            images[file.name] = found
    sizes = sorted(meta["pixel_size_um"] for meta in images.values() if meta.get("pixel_size_um"))
    if not images:
        return {}
    return {"pixel_size_um": sizes[len(sizes) // 2] if sizes else None, "images": images}


def pixel_size_um(folder: str | Path) -> float | None:
    """The µm per pixel an image folder's metadata gives; None when it gives none."""
    return folder_metadata(folder).get("pixel_size_um") or None


def _float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
