"""Gating: the settings applied when a file's stored rows are read, never by running its engine again.

An engine detects and measures once and stores every object. Gating chooses what is counted out of
those rows: a video's window (the skipped ends, where droplets form and leave), its gate (where
droplets are counted as they pass), the blur its outlines are unblurred by and the channel width of
L/w; an image folder's image limit, whether inclusions are shown, the slide height, and the
corrections made by hand on its droplets. Changing any of them is a new summary from the same rows.
"""

from __future__ import annotations

import json
import math
from typing import Any

from admet.core.engine import ParamKind

# The gating settings, in the order their columns go: the setting, its label, its kind, the engines it
# applies to. Each is a column of the Gating table and a field of the Gating editor.
GATING_FIELDS: tuple[tuple[str, str, ParamKind, tuple[str, ...]], ...] = (
    ("skip_left_pct", "Skip left, %", ParamKind.FLOAT, ("opencv",)),
    ("skip_right_pct", "Skip right, %", ParamKind.FLOAT, ("opencv",)),
    ("gate_pct", "Gate, %", ParamKind.FLOAT, ("opencv",)),
    ("exposure_us", "Exposure, µs", ParamKind.FLOAT, ("opencv",)),
    ("camera_fps", "Camera fps", ParamKind.FLOAT, ("opencv",)),
    ("blur_share", "Blur share", ParamKind.FLOAT, ("opencv",)),
    ("channel_width_um", "Channel width, µm", ParamKind.FLOAT, ("opencv",)),
    ("frame_limit", "Image limit", ParamKind.INTEGER, ("cellpose",)),
    ("detect_inclusions", "Detect inclusions", ParamKind.BOOLEAN, ("cellpose",)),
    ("slide_height_um", "Slide height, µm", ParamKind.FLOAT, ("cellpose",)),
)
GATING_KINDS = {name: kind for name, _label, kind, _applies in GATING_FIELDS}
GATING_COLUMN_LABELS = {name: label for name, label, _kind, _applies in GATING_FIELDS}
GATING_KEYS = {engine: tuple(name for name, _label, _kind, applies in GATING_FIELDS if engine in applies)
               for engine in ("opencv", "cellpose")}
# What gating leaves out of the count, and how it is said.
REASONS = ("window", "frame_limit", "corrections", "measurement")
REASON_LABELS = {"window": "outside the skip zones", "frame_limit": "beyond the image limit",
                 "corrections": "switched off by hand", "measurement": "outside measurement range"}


def outside_ranges(values: dict, ranges: dict) -> bool:
    """A measurement must exist and fall within each selected inclusive range."""
    for field, (low, high) in ranges.items():
        value = values.get(field)
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return True
        if (low is not None and value < low) or (high is not None and value > high):
            return True
    return False


def gating_key(gating: dict[str, Any] | None) -> str:
    """A file's gating, its read settings and its corrections, as one line of JSON, to tell two apart."""
    gating = gating if isinstance(gating, dict) else {}
    read = {key: _plain(value) for key, value in sorted((gating.get("read") or {}).items())}
    return json.dumps({"read": read, "corrections": gating.get("corrections") or {}}, sort_keys=True, default=str)


def window_bounds(width: float, skip_left_pct: float, skip_right_pct: float) -> tuple[int, int]:
    """The columns droplets are counted in, px: the frame less the skipped ends; the whole width when the
    skips would meet."""
    low = round(width * float(skip_left_pct or 0.0) / 100)
    high = int(width) - round(width * float(skip_right_pct or 0.0) / 100)
    return (low, high) if low < high else (0, int(width))


def in_window(bbox_x: float | None, bbox_width: float | None, low: int, high: int) -> bool:
    """Whether a detection lies inside the window; one without a box does."""
    if bbox_x is None or bbox_width is None:
        return True
    return bbox_x > low and bbox_x + bbox_width < high


def report_text(report: dict[str, Any] | None) -> str:
    """What gating left out, in one line: "3 outside the skip zones · 2 switched off by hand"; empty when
    nothing was."""
    if not report:
        return ""
    left_out = report.get("left_out") or {}
    return " · ".join(f"{left_out[reason]} {REASON_LABELS[reason]}" for reason in REASONS if left_out.get(reason))


def _plain(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return number if math.isfinite(number) else None
