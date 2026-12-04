"""A recording at a glance: 128 of its frames in one image, denser towards its start and end, each
tinted green where the live QC passed at that moment."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from admet.engines.acquisition.camera.qc import MIN_DROPLETS

FRAMES = 128                      # frames in the grid
COLUMNS = 16                      # a 16 × 8 grid
TILE_WIDTH = 320                  # wider frames are shrunk to this
QC_CV_LIMIT = 5.0                 # a frame's QC passed with its CV of L under this, %
QC_REACH_S = 1.0                  # a QC row further than this from a frame says nothing of it
TINT = (0, 200, 0)                # BGR
TINT_WEIGHT = 0.3


def grid_positions(count: int, frames: int = FRAMES) -> list[int]:
    """FRAMES frame indices of COUNT, cosine-spaced from the first to the last: the k-th at
    (1 - cos(pi k / (FRAMES - 1))) / 2 of the way, so denser at both ends; every frame when fewer."""
    if count <= frames:
        return list(range(count))
    wanted = [(1 - math.cos(math.pi * k / (frames - 1))) / 2 * (count - 1) for k in range(frames)]
    return sorted({int(round(position)) for position in wanted})


def qc_passed(qc_rows: Iterable[dict[str, Any]], fps: float, cv_limit: float = QC_CV_LIMIT) -> Any:
    """A function of a frame index: True when the QC row nearest it in time (within 1 s) measured
    droplets (a rate above 0 from at least MIN_DROPLETS of them) with a CV of L (else of the
    diameter) under CV_LIMIT, False otherwise, None without a row near."""
    points = []
    for row in qc_rows:
        frame = _number(row.get("frame"))
        cv = _number(row.get("cv_length_percent"))
        cv = cv if cv is not None else _number(row.get("cv_percent"))
        rate, n = _number(row.get("rate_hz")), _number(row.get("n"))
        measured = rate is not None and rate > 0 and n is not None and n >= MIN_DROPLETS
        if frame is not None:
            points.append((frame, cv if measured else None))
    frames = np.array([p[0] for p in points])

    def passed(index: int) -> bool | None:
        if not points or fps <= 0:
            return None
        nearest = int(np.argmin(np.abs(frames - index)))
        if abs(frames[nearest] - index) / fps > QC_REACH_S:
            return None
        cv = points[nearest][1]
        return cv is not None and cv < cv_limit

    return passed


def frame_grid(video: str | Path, out: str | Path | None = None, *, frames: int = FRAMES, columns: int = COLUMNS,
               qc_rows: Iterable[dict[str, Any]] | None = None, fps: float = 0.0,
               cv_limit: float = QC_CV_LIMIT) -> Path:
    """The grid of VIDEO's frames (cosine-spaced, see grid_positions) written as a PNG beside it (or
    to OUT), read left to right, top to bottom, each frame labelled with its index and its second.
    With QC_ROWS (data.csv's qc rows of this video, with their frame) a frame whose nearest QC row
    passed (see qc_passed) is tinted green. FPS is the recording's (the video's own when 0). Its path; ValueError if
    the video has no frames."""
    import cv2

    video = Path(video)
    out = Path(out) if out else video.with_suffix(".grid.png")
    capture = cv2.VideoCapture(str(video))
    try:
        count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) if capture.isOpened() else 0
        if count <= 0:
            raise ValueError(f"{video.name} has no frames to show")
        fps = fps or float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
        passed = qc_passed(qc_rows or [], fps, cv_limit)
        tiles = []
        for index in grid_positions(count, frames):
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(index))
            ok, frame = capture.read()
            if not ok:
                continue
            tiles.append(_tile(frame, index, fps, passed(index)))
    finally:
        capture.release()
    if not tiles:
        raise ValueError(f"{video.name}: no frame could be read")
    height, width = tiles[0].shape[:2]
    rows = math.ceil(frames / columns)
    tiles += [np.zeros((height, width, 3), np.uint8)] * (rows * columns - len(tiles))
    cv2.imwrite(str(out), np.vstack([np.hstack(tiles[r * columns:(r + 1) * columns]) for r in range(rows)]))
    return out


def _tile(frame: np.ndarray, index: int, fps: float, passed: bool | None) -> np.ndarray:
    import cv2

    frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR) if frame.ndim == 2 else frame
    if frame.shape[1] > TILE_WIDTH:
        frame = cv2.resize(frame, (TILE_WIDTH, max(1, round(frame.shape[0] * TILE_WIDTH / frame.shape[1]))),
                           interpolation=cv2.INTER_AREA)
    if passed:
        frame = cv2.addWeighted(frame, 1 - TINT_WEIGHT, np.full_like(frame, TINT), TINT_WEIGHT, 0)
    label = f"{index}  {index / fps:.2f} s" if fps > 0 else str(index)
    for colour, thickness in (((0, 0, 0), 2), ((255, 255, 255), 1)):
        cv2.putText(frame, label, (3, 12), cv2.FONT_HERSHEY_SIMPLEX, 0.35, colour, thickness, cv2.LINE_AA)
    return frame


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
