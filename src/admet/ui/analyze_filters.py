"""Filters: plain ranges on the measured properties of the raw detections, kept or excluded.

Engines detect and measure; they class nothing. The Filter step chooses what is worked with: from
every object an engine stored, the filters keep the whole ones (not cut by the frame's edge), those
in a size window (d_eq for an image, L along the channel for a video), and, when ticked, those within
a circularity and an interior-brightness range. The outcome is kept or excluded, with the filter that
excluded an object named; the summary is made of the kept ones. Filters are the same for every
engine, kept per sample in analyze's registry, and applied to the stored rows, never by detection.
"""

from __future__ import annotations

import math
from statistics import median, pstdev
from typing import Any

from admet.core.droplets import plug_volume_nl
from admet.core.engine import ParamKind

# The filters in the order they are shown and judged: the setting, its label, its kind, its default.
FILTER_FIELDS: tuple[tuple[str, str, ParamKind, Any], ...] = (
    ("whole", "Whole objects only", ParamKind.BOOLEAN, True),
    ("edge_margin_px", "Cut margin, px", ParamKind.FLOAT, 2.0),
    ("size_min", "Size min, µm", ParamKind.FLOAT, None),
    ("size_max", "Size max, µm", ParamKind.FLOAT, None),
    ("circularity_on", "Circularity", ParamKind.BOOLEAN, False),
    ("circularity_min", "Circ. min", ParamKind.FLOAT, 0.0),
    ("circularity_max", "Circ. max", ParamKind.FLOAT, 1.0),
    ("brightness_on", "Brightness", ParamKind.BOOLEAN, False),
    ("brightness_min", "Bright. min", ParamKind.FLOAT, 0.0),
    ("brightness_max", "Bright. max", ParamKind.FLOAT, 2.0),
)
FILTER_DEFAULTS = {name: default for name, _label, _kind, default in FILTER_FIELDS}
FILTER_KINDS = {name: kind for name, _label, kind, _default in FILTER_FIELDS}
REASONS = ("cut", "size", "circularity", "brightness")
REASON_LABELS = {"cut": "cut by the edge", "size": "outside the size window", "circularity": "outside circularity",
                 "brightness": "outside brightness"}
REASON_FILTERS = {"cut": "whole", "size": "size window", "circularity": "circularity", "brightness": "brightness"}
SIZE_WINDOW_PCT = 25.0                 # the size window a sample starts with: the mode ± this


def filter_settings(filters: dict[str, Any] | None) -> dict[str, Any]:
    """A sample's filters with every one present and typed; a size bound left empty is None, no bound."""
    given = filters if isinstance(filters, dict) else {}
    out: dict[str, Any] = {}
    for name, _label, kind, default in FILTER_FIELDS:
        value = given.get(name, default)
        if kind is ParamKind.BOOLEAN:
            out[name] = bool(default if value is None else value)
        else:
            number = _num(value)
            out[name] = number if number is not None else (None if default is None else float(default))
    return out


def filters_key(filters: dict[str, Any] | None) -> str:
    """The filters as one line of JSON, to tell two sets apart."""
    import json

    return json.dumps(filter_settings(filters), sort_keys=True)


def object_properties(values: dict[str, Any], *, scale: float, engine: str, frame: tuple[int, int] | None = None,
                      channel_um: float = 0.0, blur_px: float = 0.0, margin_px: float = 2.0) -> dict[str, Any]:
    """One object's properties, in µm where they are sizes, from a stored row's values.

    A video's size is L, its length along the channel, the blur streak taken off; an image's is d_eq.
    Brightness is the object's interior over the frame's background, 1 being as bright as the empty
    field; None when the engine did not measure it. Cut says whether the object touches the frame's
    edge within MARGIN_PX: a video's left and right edges (the walls bound it above and below), an
    image's four; None without a bounding box or frame size.
    """
    to_um = 1.0 if values.get("diameter_um") is not None and values.get("diameter_px") is None else scale
    diameter = _num(values.get("diameter_px", values.get("equivalent_diameter", values.get("diameter"))))
    if diameter is None:
        diameter = _num(values.get("diameter_um"))
    area = _num(values.get("area_px", values.get("area")))
    if area is None:
        area = _num(values.get("area_um2"))
    length, height = _num(values.get("length_subpx")), _num(values.get("height_subpx"))
    d_eq = diameter * to_um if diameter is not None else None
    L = max(length - blur_px, 0.0) * scale if length else None
    W = height * scale if height else None
    interior, background = _num(values.get("interior_mean")), _num(values.get("background_mean"))
    brightness = interior / background if interior is not None and background else None
    x, y = _num(values.get("centroid_x", values.get("center_x"))), _num(values.get("centroid_y", values.get("center_y")))
    cut = _cut(values, frame, margin_px, edges="x" if engine == "opencv" else "all")
    size = L if L else d_eq
    if L and W and channel_um:
        volume = plug_volume_nl(L, W, channel_um)
    elif d_eq:
        volume = math.pi / 6 * d_eq ** 3 / 1e6
    else:
        volume = 0.0
    return {"size": size, "d_eq": d_eq, "length": L, "width": W, "area": area * to_um * to_um if area else None,
            "circularity": _num(values.get("circularity")), "solidity": _num(values.get("solidity")),
            "brightness": brightness, "x": x, "y": y, "cut": cut, "volume_nl": volume,
            "inclusions": _num(values.get("inclusions"))}


def _cut(values: dict[str, Any], frame: tuple[int, int] | None, margin: float, *, edges: str) -> bool | None:
    x, y = _num(values.get("bbox_x")), _num(values.get("bbox_y"))
    w, h = _num(values.get("bbox_width")), _num(values.get("bbox_height"))
    if frame is None or x is None or w is None or not frame[0]:
        return None
    width, height = frame
    if x <= margin or x + w >= width - margin:
        return True
    if edges == "all" and (y is None or h is None or not height):
        return None
    return edges == "all" and (y <= margin or y + h >= height - margin)


def mode_size(sizes: list[float], pct: float = SIZE_WINDOW_PCT) -> float:
    """The main mode: the median of the sizes within ±PCT % of the densest size, the window moved onto
    its own median until it settles; 0 without sizes."""
    sizes = [s for s in sizes if s and s > 0]
    if not sizes:
        return 0.0
    low, high = min(sizes), max(sizes)
    if high > low:
        bins = 24
        counts = [0] * bins
        for s in sizes:
            counts[min(bins - 1, int((s - low) / (high - low) * bins))] += 1
        densest = max(range(bins), key=lambda i: (counts[i], -i))
        centre = low + (high - low) * (densest + 0.5) / bins
    else:
        centre = low
    for _ in range(5):
        inside = [s for s in sizes if abs(s - centre) <= centre * pct / 100]
        if not inside:
            break
        moved = median(inside)
        if abs(moved - centre) < 1e-9:
            break
        centre = moved
    return float(centre)


def size_window(sizes: list[float], pct: float = SIZE_WINDOW_PCT) -> tuple[float, float] | None:
    """The size window a sample starts with: the main mode ± PCT %, rounded; None without sizes."""
    mode = mode_size(sizes, pct)
    if not mode:
        return None
    return round(mode * (1 - pct / 100), 2), round(mode * (1 + pct / 100), 2)


def judge(props: dict[str, Any], filters: dict[str, Any] | None) -> str | None:
    """Why an object is excluded, the first filter it fails in order (cut, size, circularity, brightness);
    None when it is kept. A property the engine did not measure fails no filter."""
    filters = filter_settings(filters)
    if filters["whole"] and props.get("cut"):
        return "cut"
    size = props.get("size")
    if size is not None:
        if filters["size_min"] is not None and size < filters["size_min"]:
            return "size"
        if filters["size_max"] is not None and size > filters["size_max"]:
            return "size"
    circularity = props.get("circularity")
    if filters["circularity_on"] and circularity is not None and not (
            filters["circularity_min"] <= circularity <= filters["circularity_max"]):
        return "circularity"
    brightness = props.get("brightness")
    if filters["brightness_on"] and brightness is not None and not (
            filters["brightness_min"] <= brightness <= filters["brightness_max"]):
        return "brightness"
    return None


def apply_filters(objects: list[dict[str, Any]], filters: dict[str, Any] | None) -> list[str | None]:
    """Each object's outcome under the filters, in the objects' order: None kept, else the reason."""
    settings = filter_settings(filters)
    return [judge(props, settings) for props in objects]


def filter_report(objects: list[dict[str, Any]], outcomes: list[str | None], filters: dict[str, Any] | None) -> dict[str, Any]:
    """What the filters did: how many objects were kept and excluded, the excluded share of the volume, the
    kept objects' median size and CV, and per filter what it removed by count and volume share."""
    total_volume = sum(o.get("volume_nl") or 0.0 for o in objects)
    removed: dict[str, dict[str, Any]] = {}
    for reason in REASONS:
        members = [o for o, why in zip(objects, outcomes) if why == reason]
        volume = sum(o.get("volume_nl") or 0.0 for o in members)
        removed[reason] = {"count": len(members),
                           "volume_pct": round(volume / total_volume * 100, 2) if total_volume else 0.0}
    kept = [o for o, why in zip(objects, outcomes) if why is None]
    sizes = [o["size"] for o in kept if o.get("size")]
    centre = median(sizes) if sizes else 0.0
    settings = filter_settings(filters)
    excluded_volume = sum(o.get("volume_nl") or 0.0 for o, why in zip(objects, outcomes) if why is not None)
    return {"objects": len(objects), "kept": len(kept), "excluded": len(objects) - len(kept),
            "excluded_volume_pct": round(excluded_volume / total_volume * 100, 2) if total_volume else 0.0,
            "median": round(centre, 3),
            "cv_pct": round(pstdev(sizes) / centre * 100, 3) if len(sizes) > 1 and centre else 0.0,
            "size_window": [settings["size_min"], settings["size_max"]], "removed": removed}


def report_text(report: dict[str, Any] | None) -> str:
    """The exclusions in one line: "3 cut by the edge 0.4 % · 2 outside the size window 12.1 %"; empty when
    nothing was excluded."""
    if not report:
        return ""
    parts = []
    for reason in REASONS:
        entry = (report.get("removed") or {}).get(reason) or {}
        if entry.get("count"):
            parts.append(f"{entry['count']} {REASON_LABELS[reason]} {entry.get('volume_pct', 0):g} %")
    return " · ".join(parts)


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
