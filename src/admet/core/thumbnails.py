"""A recording at a glance: 64 of its frames, evenly spread from the first to the last, in one image."""

from __future__ import annotations

from pathlib import Path

import numpy as np

GRID = 8                          # an 8 × 8 grid: 64 frames


def frame_grid(video: str | Path, out: str | Path | None = None, *, grid: int = GRID) -> Path:
    """The grid of VIDEO's frames written as a PNG beside it (or to OUT), read left to right, top to
    bottom, each frame with its number in the corner; its path. ValueError if the video has no frames."""
    import cv2

    video = Path(video)
    out = Path(out) if out else video.with_suffix(".grid.png")
    capture = cv2.VideoCapture(str(video))
    try:
        count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) if capture.isOpened() else 0
        if count <= 0:
            raise ValueError(f"{video.name} has no frames to show")
        wanted = np.linspace(0, count - 1, min(grid * grid, count)).astype(int)
        tiles = []
        for index in wanted:
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(index))
            ok, frame = capture.read()
            if not ok:
                continue
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
            cv2.putText(frame, str(int(index)), (3, 12), cv2.FONT_HERSHEY_SIMPLEX, 0.35, 255, 1, cv2.LINE_AA)
            tiles.append(frame)
    finally:
        capture.release()
    if not tiles:
        raise ValueError(f"{video.name}: no frame could be read")
    height, width = tiles[0].shape[:2]
    tiles += [np.zeros((height, width), np.uint8)] * (grid * grid - len(tiles))
    rows = [np.hstack(tiles[r * grid:(r + 1) * grid]) for r in range(grid)]
    cv2.imwrite(str(out), np.vstack(rows))
    return out
