"""Droplets and plugs by their caps, along a channel whose two walls are in view.

Between the walls every droplet spans the channel, so a frame is read as a profile along it: for
each column, the share of the channel's rows that differ from the background. A droplet's front
cap is a dark meniscus bent forward, ")", and always stands out; its rear cap, "(", is often lit
and faint. Front caps give the count, the speed and the spacing whatever the droplet's length; a
rear cap found behind its front cap gives the length, and with it the volume of a sphere or, past
the channel's width, of a plug: pi/6 w^3 + 0.89 w^2 (L - w).
"""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np

SHARE_MIN = 0.06       # a column belongs to a cap when this share of the channel's rows differs
SHARE_PEAK = 0.09      # and its cap reaches this share somewhere
CAP_MIN_PX = 4         # a cap is at least this many columns wide
CAP_SPAN = 0.4         # and reaches over this share of the channel's height
LENGTH_RANGE = (0.5, 6.0)   # a droplet's length, in channel widths, between its caps


def plug_volume(length: float, width: float) -> float:
    """px³: a sphere up to the channel's width, a plug with round ends past it."""
    if length <= width:
        return float(np.pi / 6 * length ** 3)
    return float(np.pi / 6 * width ** 3 + 0.89 * width ** 2 * (length - width))


def _runs(on: np.ndarray) -> list[tuple[int, int]]:
    edges = np.flatnonzero(np.diff(np.concatenate(([0], on.astype(np.int8), [0]))))
    return list(zip(edges[::2], edges[1::2]))


def _caps(mask: np.ndarray, x_offset: int = 0) -> list[dict[str, Any]]:
    """The caps in a mask of the channel's rows: columns, and which way each bends."""
    share = np.convolve(mask.mean(axis=0), np.ones(3) / 3, mode="same")
    height = mask.shape[0]
    found = []
    for start, end in _runs(share > SHARE_MIN):
        if end - start < CAP_MIN_PX or share[start:end].max() < SHARE_PEAK:
            continue
        rows = np.flatnonzero(mask[:, start:end].any(axis=1))
        if len(rows) < CAP_SPAN * height:
            continue
        xs = np.array([np.flatnonzero(mask[r, start:end]).mean() for r in rows]) + start
        bend = float(np.polyfit(rows - height / 2, xs, 2)[0])
        found.append({"x0": int(start) + x_offset, "x1": int(end) + x_offset, "bend": bend,
                      "kind": "front" if bend < 0 else "rear"})
    return found


def detect_caps(matched: np.ndarray, background: np.ndarray, walls: tuple[float, float], threshold_k: float,
                min_threshold: float, line_px: int = 1) -> dict[str, Any]:
    """Front caps, and the droplets whose rear cap was found too, in a frame matched to its background."""
    top, bottom = int(round(walls[0])) + line_px + 1, int(round(walls[1])) - line_px
    width_px = float(walls[1] - walls[0])
    frame_width = matched.shape[1]
    signed = background.astype(np.float32) - matched.astype(np.float32)
    dark = cv2.GaussianBlur(np.clip(signed, 0, None), (3, 3), 0)[top:bottom]
    either = cv2.GaussianBlur(np.abs(signed), (3, 3), 0)[top:bottom]

    def above_noise(image: np.ndarray) -> tuple[np.ndarray, float, float]:
        sigma = 1.4826 * float(np.median(np.abs(image - np.median(image)))) + 0.5
        threshold = max(min_threshold, threshold_k * sigma)
        return image > threshold, sigma, threshold

    darker, sigma, threshold = above_noise(dark)
    differs, _, _ = above_noise(either)

    fronts = [c for c in _caps(darker) if c["kind"] == "front" and c["x1"] < frame_width - 1]
    outlines = _caps(differs)
    centre_y = (top + bottom) / 2
    droplets = []
    previous = 0                                               # a rear cap lies after the droplet ahead's front
    for front in sorted(fronts, key=lambda c: c["x1"]):
        rear = None
        for run in outlines:                                   # a short droplet: both caps in one run
            if previous <= run["x0"] <= front["x0"] < run["x1"] and front["x0"] - run["x0"] >= 0.3 * width_px:
                rear = run["x0"]
        if rear is None:
            behind = [r for r in outlines if r["kind"] == "rear" and previous <= r["x0"] and r["x1"] <= front["x0"]]
            if behind:
                rear = max(behind, key=lambda r: r["x1"])["x0"]
        previous = front["x1"]
        if rear is None or rear <= 0:
            continue
        length = front["x1"] - rear
        if not LENGTH_RANGE[0] * width_px <= length <= LENGTH_RANGE[1] * width_px:
            continue
        volume = plug_volume(length, width_px)
        droplets.append({
            "area": float(length * (bottom - top)), "perimeter": float(2 * (length + bottom - top)),
            "centroid_x": float(front["x1"]), "centroid_y": float(centre_y),
            "bbox_x": int(rear), "bbox_y": int(top), "bbox_width": int(length), "bbox_height": int(bottom - top),
            "circularity": 0.0, "solidity": 1.0,
            "equivalent_diameter": float((6 * volume / np.pi) ** (1 / 3)),
            "length": float(length), "volume_px3": volume, "front_x": float(front["x1"]),
        })
    return {"fronts": [float(f["x1"]) for f in fronts], "droplets": droplets, "sigma": sigma, "threshold": threshold,
            "band": (top, bottom), "darker": darker, "differs": differs}
