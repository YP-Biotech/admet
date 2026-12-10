"""Every stage of droplet detection on one image of a folder, to see how a row's settings behave.

Cellpose is the slow part, so the stages come from the folder's stored run: the min-projection and
the masks it segmented are in the run's cache, beside its rows. The image is the min-projection
with its contrast equalised, the masks are filled in turn, the measured objects are the masks'
outlines with their equivalent diameters; the gate classes are drawn by the view, which knows the
sample's main mode.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .cache import Cache
from .config import load_config
from .detection import CellposeDetection

STAGES = ("image", "masks", "objects")
MASK_COLOURS = ((60, 200, 90), (230, 160, 40), (60, 120, 230), (200, 60, 200), (40, 210, 220), (220, 120, 60))
OUTLINE, TEXT = (60, 200, 90), (230, 230, 230)


def image_stages(folder: str | Path, result_dir: str | Path | None, frame_id: int, *, px_to_um: float = 0.0) -> dict[str, Any]:
    """The stages of one image as 8-bit BGR images, with the masks' count and outlines; or an error."""
    detector = CellposeDetection(use_cache=False)
    groups = detector.load_and_group_images(folder)
    files = groups.get(int(frame_id))
    if not files:
        return {"error": f"No image {frame_id} in {Path(folder).name}"}
    key_file = files[0][1].name
    cache = Cache(load_config(), cache_dir=result_dir) if result_dir else None
    if cache is None or not cache.has_frame(key_file):
        return {"error": "Run the folder first: the segmentation stages come from its stored run"}
    cached = cache.load_frame(key_file)
    projection = np.asarray(cached["min_projection"]).astype(np.uint8)
    coords = cached["droplet_coords"]
    image = cv2.cvtColor(projection, cv2.COLOR_GRAY2BGR)
    masks = image.copy()
    objects = image.copy()
    outlines = []
    for index, coordinates in enumerate(coords):
        points = _points(coordinates)
        if points is None:
            continue
        outlines.append(points)
        colour = MASK_COLOURS[index % len(MASK_COLOURS)]
        layer = masks.copy()
        cv2.fillPoly(layer, [points], colour)
        cv2.addWeighted(layer, 0.55, masks, 0.45, 0, masks)
        cv2.polylines(objects, [points], True, OUTLINE, 2)
        area = float(cv2.contourArea(points))
        diameter = (4 * area / np.pi) ** 0.5
        x, y, w, _h = cv2.boundingRect(points)
        label = f"{diameter * px_to_um:.0f} µm" if px_to_um else f"{diameter:.0f} px"
        cv2.putText(objects, label, (x, max(y - 4, 12)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, TEXT, 1, cv2.LINE_AA)
    return {"error": "", "count": len(outlines), "outlines": outlines,
            "images": {"image": image, "masks": masks, "objects": objects}}


def _points(coordinates: Any) -> np.ndarray | None:
    """A mask's outline as the integer points OpenCV draws; None for fewer than three."""
    if isinstance(coordinates, str):
        values = [float(v) for v in coordinates.split(",") if v != ""]
    else:
        values = [float(v) for v in np.asarray(coordinates, dtype=float).ravel()]
    if len(values) < 6:
        return None
    return np.asarray(values, dtype=np.int32).reshape(-1, 1, 2)
