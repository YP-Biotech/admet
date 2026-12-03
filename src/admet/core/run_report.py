"""A run at a glance as one PNG: pressures, flows and the live QC on one time axis, drawn with OpenCV;
and a recording measured in full set against its live QC (report2.png)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Iterable

import numpy as np

WIDTH, HEIGHT = 1200, 1000
LEFT, RIGHT, TOP, BOTTOM, GAP = 80, 70, 64, 45, 30
CHANNELS = (("oil", (0, 138, 208)), ("M1", (185, 122, 42)), ("M2", (74, 154, 58)))     # BGR
QC_COLOUR = (176, 79, 122)
CV_COLOUR = (140, 140, 140)
FULL_COLOUR = (160, 90, 20)
INK, FAINT, GRID_LINE = (40, 40, 40), (110, 110, 110), (232, 232, 232)
FONT = 0                                                                                 # cv2.FONT_HERSHEY_SIMPLEX


def draw_run_report(rows: Iterable[dict[str, Any]], out_path: str | Path, *, title: str = "") -> Path:
    """Four panels over the seconds from the first row: pressures, flows (spikes clipped), the live
    QC's rate and its diameter with their half-widths as bands, the CV on a right-hand axis. ROWS
    are timeline rows (a QC row has a state); the PNG written to OUT_PATH, its path."""
    import cv2

    rows = list(rows)
    times = [_number(row.get("elapsed_s")) for row in rows]
    origin = min((t for t in times if t is not None), default=0.0)
    fluidics = [(t - origin, row) for t, row in zip(times, rows) if t is not None and not row.get("state")]
    qc = [(t - origin, row) for t, row in zip(times, rows) if t is not None and row.get("state")]
    span = max([t for t, _row in fluidics + qc] + [1.0])

    image = np.full((HEIGHT, WIDTH, 3), 255, np.uint8)
    _text(image, title, (LEFT, 30), 0.65, INK, 2)
    height = (HEIGHT - TOP - BOTTOM - 3 * GAP) // 4
    boxes = [(TOP + i * (height + GAP), height) for i in range(4)]
    unit = next((str(row["diameter_unit"]) for _t, row in qc if row.get("diameter_unit")), "px")
    rated = [(t, row) for t, row in qc if _number(row.get("rate_hz"))]

    _panel(image, boxes[0], span, "pressure, mbar",
           [_series(fluidics, f"pressure_{i}_mbar", name, colour) for i, (name, colour) in enumerate(CHANNELS)])
    _panel(image, boxes[1], span, "flow, uL/min",
           [_series(fluidics, f"flow_{i}_ul_min", name, colour) for i, (name, colour) in enumerate(CHANNELS)],
           clip=99.5)
    _panel(image, boxes[2], span, "live QC rate, Hz", [_series(rated, "rate_hz", "rate", QC_COLOUR, "rate_half")])
    _panel(image, boxes[3], span, f"live QC diameter, {unit}",
           [_series(qc, "diameter", "diameter", QC_COLOUR, "diameter_half")],
           right=_series(qc, "cv_percent", "CV, %", CV_COLOUR))
    _x_axis(image, boxes[-1], span)
    out = Path(out_path)
    cv2.imwrite(str(out), image)
    return out


def draw_analysis_report(tracks: list[dict[str, Any]], rows: Iterable[dict[str, Any]], fps: float,
                         out_path: str | Path, title: str = "", *, frames: int = 0, notes: Iterable[str] = ()) -> Path:
    """A recording measured in full against its live QC, over the seconds of video: the rate per
    second, the diameter and the CV of both, the full analysis' diameters as a histogram of 1 um
    bins, and the steady window's summary with NOTES under it. TRACKS are the pipeline's, ROWS the
    run's data.csv rows of this video (their frame puts them on the video's clock); the PNG, its path."""
    import cv2

    from admet.core.full_analysis import duration_s, per_second, qc_points, summarise

    rows = list(rows)
    bins = per_second(tracks, fps, frames)
    qc = qc_points(rows, fps)
    summary = summarise(tracks, rows, fps, frames)
    span = max(duration_s(tracks, fps, frames), max((p["t"] for p in qc), default=0.0), 1.0)
    unit = next((p["unit"] for p in qc), "px")

    image = np.full((HEIGHT, WIDTH, 3), 255, np.uint8)
    _text(image, title, (LEFT, 30), 0.65, INK, 2)
    height = 170
    boxes = [(TOP + i * (height + GAP), height) for i in range(3)]
    middles = [(b["start"] + b["end"]) / 2 for b in bins]

    def full(key: str) -> dict[str, Any] | None:
        points = [(t, b[key]) for t, b in zip(middles, bins) if b[key] is not None]
        return {"t": np.array([p[0] for p in points]), "y": np.array([p[1] for p in points]), "label": "full",
                "colour": FULL_COLOUR, "half": None} if points else None

    def live(key: str) -> dict[str, Any] | None:
        points = [(p["t"], p[key]) for p in qc if p[key] is not None and (key != "rate" or p[key] > 0)]
        return {"t": np.array([p[0] for p in points]), "y": np.array([p[1] for p in points]), "label": "live QC",
                "colour": QC_COLOUR, "half": None} if points else None

    in_um = unit == "um"
    _panel(image, boxes[0], span, "(a) droplets per second, Hz", [full("rate"), live("rate")])
    _panel(image, boxes[1], span, "(b) diameter, um" + ("" if in_um or not qc else f" (live QC in {unit}: not shown)"),
           [full("diameter"), live("diameter") if in_um else None])
    _panel(image, boxes[2], span, "(c) CV, %", [full("cv"), live("cv")])
    _x_axis(image, boxes[-1], span)
    steady = summary["steady"]
    if steady["found"]:
        overlay = image.copy()
        for top, box_height in boxes:
            cv2.rectangle(overlay, (_x(steady["start_s"], span), top + 1),
                          (_x(steady["end_s"], span), top + box_height - 1), (90, 200, 90), -1)
        cv2.addWeighted(overlay, 0.1, image, 0.9, 0, dst=image)
    hist_top = boxes[-1][0] + boxes[-1][1] + 75
    _histogram(image, (LEFT, hist_top, WIDTH // 2 - 30, HEIGHT - BOTTOM),
               [float(t.get("mean_diameter_um") or 0.0) for t in tracks])
    _summary_text(image, (WIDTH // 2 + 20, hist_top - 8), summary, list(notes))
    out = Path(out_path)
    cv2.imwrite(str(out), image)
    return out


def _histogram(image, box, values: list[float]) -> None:
    import cv2

    x0, top, x1, y1 = box
    _text(image, "(d) diameter, full analysis (1 um bins)", (x0, top - 8), 0.5, INK, 1)
    cv2.rectangle(image, (x0, top), (x1, y1), FAINT, 1)
    values = [v for v in values if v > 0 and math.isfinite(v)]
    if not values:
        _text(image, "no droplets", ((x0 + x1) // 2 - 40, (top + y1) // 2), 0.5, FAINT, 1)
        return
    low = math.floor(float(np.percentile(values, 0.5)))
    high = max(math.ceil(float(np.percentile(values, 99.5))), low + 1)
    counts, edges = np.histogram(values, bins=np.arange(low, high + 1))
    peak = max(int(counts.max()), 1)
    width = (x1 - x0) / len(counts)
    for i, count in enumerate(counts):
        if count:
            left, right = int(round(x0 + i * width)) + 1, int(round(x0 + (i + 1) * width)) - 1
            cv2.rectangle(image, (left, int(round(y1 - (y1 - top - 4) * count / peak))), (max(left, right), y1 - 1),
                          FULL_COLOUR, -1)
    step = max(1, math.ceil(len(counts) / 8))
    for i in range(0, len(edges), step):
        _text(image, f"{edges[i]:g}", (int(x0 + i * width) - 6, y1 + 16), 0.4, FAINT, 1)
    _text(image, f"max {peak}", (x1 - 70, top + 16), 0.4, FAINT, 1)


def _summary_text(image, origin, summary: dict[str, Any], notes: list[str]) -> None:
    steady = summary["steady"]
    qc = steady["live_qc"]

    def value(number: Any, digits: int = 1) -> str:
        return "-" if number is None else f"{number:.{digits}f}"

    lines = [(f"steady window {steady['start_s']:g}-{steady['end_s']:g} s (rate within "
              f"{steady['tolerance_percent']:g}% of its median)") if steady["found"]
             else "no steady window: the whole recording", ""]
    lines += [f"full: {steady['droplets']} droplets, {value(steady['rate_hz'])} Hz",
              f"  diameter {value(steady['diameter_median_um'])} um median, {value(steady['diameter_mean_um'])} um mean",
              f"  CV {value(steady['cv_percent'], 2)} %",
              f"live QC: {qc['rows']} rows, {value(qc['rate_hz'])} Hz",
              f"  diameter {value(qc['diameter'])} {qc['diameter_unit'] or 'px'}, CV {value(qc['cv_percent'], 2)} %",
              f"water (M1+M2): {value(steady['water_flow_ul_min'], 2)} uL/min",
              f"volume per droplet: {value(steady['volume_per_droplet_nl'], 4)} nL from the sensors",
              f"  vs {value(steady['sphere_volume_nl'], 4)} nL, a sphere of the median diameter", ""]
    lines += [f"whole: {summary['droplets']} droplets in {summary['duration_s']:g} s, {value(summary['rate_hz'])} Hz,"
              f" CV {value(summary['cv_percent'], 2)} %", *notes]
    x, y = origin
    for i, line in enumerate(lines):
        _text(image, line, (x, y + 18 * i), 0.45, INK, 1)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _series(rows, column, label, colour, half=None) -> dict[str, Any] | None:
    points = [(t, _number(row.get(column)), _number(row.get(half)) if half else None) for t, row in rows]
    points = [point for point in points if point[1] is not None]
    if not points:
        return None
    return {"t": np.array([p[0] for p in points]), "y": np.array([p[1] for p in points]), "label": label,
            "colour": colour, "half": np.array([p[2] or 0.0 for p in points]) if half else None}


def _limits(values: list[np.ndarray], clip: float | None = None) -> tuple[float, float]:
    data = np.concatenate(values) if values else np.array([0.0, 1.0])
    low, high = float(np.min(data)), float(np.percentile(data, clip) if clip else np.max(data))
    if high - low < 1e-9:
        low, high = low - 0.5, high + 0.5
    pad = (high - low) * 0.06
    return low - pad, high + pad


def _ticks(low: float, high: float, count: int = 5) -> list[float]:
    raw = (high - low) / count
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)
    first = math.ceil(low / step) * step
    return [first + i * step for i in range(int((high - first) / step) + 1)]


def _panel(image, box, span, title, series, *, clip=None, right=None) -> None:
    import cv2

    top, height = box
    x0, x1, y1 = LEFT, WIDTH - RIGHT, top + height
    series = [s for s in series if s is not None]
    for t in _x_ticks(span):
        x = _x(t, span)
        cv2.line(image, (x, top), (x, y1), GRID_LINE, 1)
    cv2.rectangle(image, (x0, top), (x1, y1), FAINT, 1)
    _text(image, title, (x0, top - 8), 0.5, INK, 1)
    if not series and right is None:
        _text(image, "no data", ((x0 + x1) // 2 - 30, top + height // 2), 0.5, FAINT, 1)
        return
    values = [s["y"] for s in series] + [s["y"] + s["half"] for s in series if s["half"] is not None] \
        + [s["y"] - s["half"] for s in series if s["half"] is not None]
    low, high = _limits(values, clip)
    for tick in _ticks(low, high):
        y = _y(tick, low, high, top, height)
        cv2.line(image, (x0 + 1, y), (x1 - 1, y), GRID_LINE, 1)
        _text(image, f"{tick:g}", (x0 - 8 - 8 * len(f"{tick:g}"), y + 4), 0.4, FAINT, 1)
    cv2.rectangle(image, (x0, top), (x1, y1), FAINT, 1)
    for s in series:
        if s["half"] is not None:
            _band(image, s, span, low, high, top, height)
        _line(image, s, span, low, high, top, height)
    legend = list(series)
    if right is not None:
        r_low, r_high = _limits([right["y"]])
        for tick in _ticks(r_low, r_high):
            y = _y(tick, r_low, r_high, top, height)
            cv2.line(image, (x1, y), (x1 + 4, y), FAINT, 1)
            _text(image, f"{tick:g}", (x1 + 7, y + 4), 0.4, FAINT, 1)
        _line(image, right, span, r_low, r_high, top, height, dashed=True)
        legend.append(right)
    cv2.rectangle(image, (x1 - 118, top + 4), (x1 - 6, top + 10 + 16 * len(legend)), (255, 255, 255), -1)
    cv2.rectangle(image, (x1 - 118, top + 4), (x1 - 6, top + 10 + 16 * len(legend)), GRID_LINE, 1)
    for i, s in enumerate(legend):
        x, y = x1 - 110, top + 20 + 16 * i
        cv2.line(image, (x, y - 4), (x + 22, y - 4), s["colour"], 2, cv2.LINE_AA)
        _text(image, s["label"], (x + 28, y), 0.42, INK, 1)


def _x_axis(image, box, span) -> None:
    top, height = box
    for t in _x_ticks(span):
        _text(image, f"{t:g}", (_x(t, span) - 8, top + height + 18), 0.4, FAINT, 1)
    _text(image, "time, s", ((LEFT + WIDTH - RIGHT) // 2 - 25, top + height + 38), 0.45, INK, 1)


def _x_ticks(span: float) -> list[float]:
    step = 5 if span <= 60 else 10 * math.ceil(span / 150)
    return [i * step for i in range(int(span // step) + 1)]


def _x(t: float, span: float) -> int:
    return int(round(LEFT + (WIDTH - RIGHT - LEFT) * t / span))


def _y(value: float, low: float, high: float, top: int, height: int) -> int:
    value = min(max(value, low), high)
    return int(round(top + height - height * (value - low) / (high - low)))


def _points(s, values, span, low, high, top, height) -> np.ndarray:
    return np.array([(_x(t, span), _y(v, low, high, top, height)) for t, v in zip(s["t"], values)], np.int32)


def _line(image, s, span, low, high, top, height, *, dashed=False) -> None:
    import cv2

    points = _points(s, s["y"], span, low, high, top, height)
    if len(points) == 1:
        cv2.circle(image, tuple(int(v) for v in points[0]), 2, s["colour"], -1, cv2.LINE_AA)
        return
    if not dashed:
        cv2.polylines(image, [points], False, s["colour"], 2, cv2.LINE_AA)
        return
    dash = 0
    for a, b in zip(points[:-1].astype(float), points[1:].astype(float)):
        pieces = max(1, int(np.hypot(*(b - a)) // 6))
        for k in range(pieces):
            if dash % 2 == 0:
                start, end = a + (b - a) * k / pieces, a + (b - a) * (k + 1) / pieces
                cv2.line(image, (int(start[0]), int(start[1])), (int(end[0]), int(end[1])), s["colour"], 1, cv2.LINE_AA)
            dash += 1


def _band(image, s, span, low, high, top, height) -> None:
    import cv2

    upper = _points(s, s["y"] + s["half"], span, low, high, top, height)
    lower = _points(s, s["y"] - s["half"], span, low, high, top, height)
    if len(upper) < 2:
        return
    overlay = image.copy()
    cv2.fillPoly(overlay, [np.vstack([upper, lower[::-1]])], s["colour"])
    cv2.addWeighted(overlay, 0.18, image, 0.82, 0, dst=image)


def _text(image, text, origin, scale, colour, thickness) -> None:
    import cv2

    if text:
        cv2.putText(image, str(text), (int(origin[0]), int(origin[1])), FONT, scale, colour, thickness, cv2.LINE_AA)
