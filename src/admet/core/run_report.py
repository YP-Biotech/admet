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
ALTERNATION_COLOUR = (40, 100, 220)
GROUP_COLOURS = {"S": (64, 160, 64), "M": (200, 140, 40), "L": (40, 90, 220)}                    # BGR
OTHER_GROUPS = ((150, 80, 160), (64, 160, 64), (200, 140, 40), (40, 90, 220))                     # G1..G4
ANALYSIS_HEIGHT = 1500
STEP_ROW = 18                                                                            # a step table's row, px
INK, FAINT, GRID_LINE = (40, 40, 40), (110, 110, 110), (232, 232, 232)
FONT = 0                                                                                 # cv2.FONT_HERSHEY_SIMPLEX


def draw_run_report(rows: Iterable[dict[str, Any]], out_path: str | Path, *, title: str = "") -> Path:
    """Four panels over the seconds from the first row: pressures, flows (spikes clipped), the live
    QC's rate and its L/w (length over channel width) with their half-widths as bands, the CV of L
    on a right-hand axis; a timeline from before live QC measured L/w shows the diameter and its CV.
    ROWS are timeline rows (a QC row has a state); the PNG written to OUT_PATH, its path."""
    import cv2

    out = Path(out_path)
    cv2.imwrite(str(out), run_report_image(rows, title))
    return out


def run_report_image(rows: Iterable[dict[str, Any]], title: str = "") -> np.ndarray:
    """Render the same timeline for a live view or an exported report."""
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
    rated = [(t, row) for t, row in qc if _number(row.get("rate_hz")) is not None]

    _panel(image, boxes[0], span, "pressure, mbar",
           [_series(fluidics, f"pressure_{i}_mbar", name, colour) for i, (name, colour) in enumerate(CHANNELS)])
    _panel(image, boxes[1], span, "flow, uL/min",
           [_series(fluidics, f"flow_{i}_ul_min", name, colour) for i, (name, colour) in enumerate(CHANNELS)],
           clip=99.5)
    _panel(image, boxes[2], span, "live QC rate, Hz", [_series(rated, "rate_hz", "rate", QC_COLOUR, "rate_half")])
    sized = [(t, row) for t, row in qc if _number(row.get("l_over_w"))]
    if sized:
        _panel(image, boxes[3], span, "live QC L/w (length over channel width)",
               [_series(sized, "l_over_w", "L/w", QC_COLOUR, "l_over_w_half")],
               right=_series(sized, "cv_length_percent", "CV of L, %", CV_COLOUR))
    else:
        _panel(image, boxes[3], span, f"live QC diameter, {unit}",
               [_series(qc, "diameter", "diameter", QC_COLOUR, "diameter_half")],
               right=_series(qc, "cv_percent", "CV, %", CV_COLOUR))
    _x_axis(image, boxes[-1], span)
    return image


def draw_analysis_report(tracks: list[dict[str, Any]], rows: Iterable[dict[str, Any]], fps: float,
                         out_path: str | Path, title: str = "", *, frames: int = 0, notes: Iterable[str] = (),
                         microns_per_pixel: float = 1.0, channel_width_um: float | None = None,
                         steps: list[dict[str, Any]] | None = None) -> Path:
    """A recording measured in full against its live QC, over the seconds of video: the rate per
    second, L/w (the median and its 10-90 % band) and the CV of L of both, and the size groups'
    alternation index; a strip of consecutive droplets coloured by size group; every droplet's L/w
    and its length (by group) as histograms; the steady window's summary, the groups and their
    order with NOTES under it; and with STEPS (on the video's clock) their boundaries on the panels
    and a table of each step's summary under it all. TRACKS are the pipeline's, ROWS the run's
    data.csv rows of this video (their frame puts them on the video's clock); the PNG, its path."""
    import cv2

    from admet.core.full_analysis import duration_s, l_over_w, per_second, qc_points, sequence_analysis, summarise

    rows = list(rows)
    sizes = {"microns_per_pixel": microns_per_pixel, "channel_width_um": channel_width_um}
    bins = per_second(tracks, fps, frames, **sizes)
    qc = qc_points(rows, fps)
    summary = summarise(tracks, rows, fps, frames, steps=steps, **sizes)
    sequence = sequence_analysis(tracks, fps, frames, microns_per_pixel)
    span = max(duration_s(tracks, fps, frames), max((p["t"] for p in qc), default=0.0), 1.0)

    table = summary["steps"]
    image = np.full((ANALYSIS_HEIGHT + (STEP_ROW * (len(table) + 2) + 60 if table else 0), WIDTH, 3), 255, np.uint8)
    _text(image, title, (LEFT, 30), 0.65, INK, 2)
    height = 150
    boxes = [(TOP + i * (height + GAP), height) for i in range(4)]
    middles = [(b["start"] + b["end"]) / 2 for b in bins]

    def full(key: str, label: str = "full") -> dict[str, Any] | None:
        points = [(t, b) for t, b in zip(middles, bins) if b[key] is not None]
        if not points:
            return None
        series = {"t": np.array([p[0] for p in points]), "y": np.array([p[1][key] for p in points]), "label": label,
                  "colour": FULL_COLOUR, "half": None}
        if key == "lw":
            series |= {"lo": np.array([p[1]["lw_lo"] for p in points]), "hi": np.array([p[1]["lw_hi"] for p in points])}
        return series

    def live(key: str) -> dict[str, Any] | None:
        points = [(p["t"], p[key]) for p in qc if p[key] is not None and (key != "rate" or p[key] > 0)]
        return {"t": np.array([p[0] for p in points]), "y": np.array([p[1] for p in points]), "label": "live QC",
                "colour": QC_COLOUR, "half": None} if points else None

    width_text = f"w = {channel_width_um:g} um" if channel_width_um else "no channel width: not shown"
    _panel(image, boxes[0], span, "(a) droplets per second, Hz", [full("rate"), live("rate")])
    _panel(image, boxes[1], span, f"(b) L/w, length over the channel width ({width_text}); band: 10-90 %",
           [full("lw", "full, median"), live("lw")])
    _panel(image, boxes[2], span, "(c) CV of L, %", [full("cv"), live("cv_length")])
    alternation = [((b["start"] + b["end"]) / 2, b["index"]) for b in sequence["alternation_per_second"]
                   if b["index"] is not None]
    _panel(image, boxes[3], span, "(f) alternation index: share of droplets in an S-L pair",
           [{"t": np.array([p[0] for p in alternation]), "y": np.array([p[1] for p in alternation]),
             "label": "S-L pairs", "colour": ALTERNATION_COLOUR, "half": None} if alternation else None])
    _x_axis(image, boxes[-1], span)
    steady = summary["steady"]
    if steady["found"]:
        overlay = image.copy()
        for top, box_height in boxes:
            cv2.rectangle(overlay, (_x(steady["start_s"], span), top + 1),
                          (_x(steady["end_s"], span), top + box_height - 1), (90, 200, 90), -1)
        cv2.addWeighted(overlay, 0.1, image, 0.9, 0, dst=image)
    for step in steps or []:
        for top, box_height in boxes:
            for edge in (step["start_s"], step["end_s"]):
                if 0 <= edge <= span:
                    _dotted(image, _x(edge, span), top + 1, top + box_height - 1)
        if 0 <= step["start_s"] < span:
            _text(image, step["name"], (_x(step["start_s"], span) + 3, boxes[0][0] + 14), 0.38, FAINT, 1)
    strip_top = boxes[-1][0] + boxes[-1][1] + 80
    _strip(image, strip_top, sequence)
    hist_top = strip_top + 135
    hist_height = (ANALYSIS_HEIGHT - BOTTOM - hist_top - 50) // 2
    _histogram(image, (LEFT, hist_top, WIDTH // 2 - 30, hist_top + hist_height),
               [v for v in (l_over_w(t, microns_per_pixel, channel_width_um) for t in tracks) if v is not None])
    _length_histogram(image, (LEFT, hist_top + hist_height + 50, WIDTH // 2 - 30, ANALYSIS_HEIGHT - BOTTOM),
                      tracks, sequence)
    _summary_text(image, (WIDTH // 2 + 20, hist_top - 8), summary, list(notes), sequence, channel_width_um)
    if table:
        _step_table(image, ANALYSIS_HEIGHT + 10, table)
    out = Path(out_path)
    cv2.imwrite(str(out), image)
    return out


STEP_TABLE = (("step", "step", None), ("L um", "length_um", 1), ("W um", "width_um", 1), ("L/w", "l_over_w", 3),
              ("CV L %", "cv_length_percent", 2), ("drift %", "drift_percent_per_10s", 2), ("steady", "steady", None),
              ("rate Hz", "rate_hz", 1), ("n", "droplets", 0), ("phi", "phi", 3), ("oil mbar", "oil_mbar", 0),
              ("M1 mbar", "m1_mbar", 0), ("M2 mbar", "m2_mbar", 0), ("vol nL*", "volume_sensor_nl", 3))


def _step_table(image, top: int, steps: list[dict[str, Any]]) -> None:
    """Each step's summary as a row, read from 3 s after the step's start; an unsteady step in red."""
    import cv2

    x0, x1 = LEFT, WIDTH - RIGHT
    _text(image, "(h) steps, each from 3 s after its start; drift: of L/w, % per 10 s; steady: drift < 1 % and CV of L < 5 %",
          (x0, top + 12), 0.5, INK, 1)
    _text(image, "* volume sensor-based (water flow / rate), unverified: the flow sensors' offsets and scales are not checked",
          (x0, top + 30 + STEP_ROW * (len(steps) + 2)), 0.4, FAINT, 1)
    width = (x1 - x0) / len(STEP_TABLE)
    y = top + 22 + STEP_ROW
    cv2.line(image, (x0, y + 5), (x1, y + 5), FAINT, 1)
    for column, (label, _key, _digits) in enumerate(STEP_TABLE):
        _text(image, label, (int(x0 + column * width), y), 0.4, INK, 1)
    for step in steps:
        y += STEP_ROW
        colour = INK if step["steady"] else (40, 40, 200)
        for column, (_label, key, digits) in enumerate(STEP_TABLE):
            value = step.get(key)
            text = ("yes" if value else "NO") if key == "steady" else str(value) if digits is None \
                else "-" if value is None else f"{value:.{digits}f}"
            _text(image, text[:14], (int(x0 + column * width), y), 0.4, colour, 1)


def _dotted(image, x: int, top: int, bottom: int) -> None:
    for y in range(top, bottom, 6):
        image[y:min(y + 3, bottom), x] = FAINT


def _histogram(image, box, values: list[float]) -> None:
    import cv2

    x0, top, x1, y1 = box
    _text(image, "(d) L/w of every droplet, full analysis (0.005 bins)", (x0, top - 8), 0.5, INK, 1)
    cv2.rectangle(image, (x0, top), (x1, y1), FAINT, 1)
    values = [v for v in values if v > 0 and math.isfinite(v)]
    if not values:
        _text(image, "no droplets", ((x0 + x1) // 2 - 40, (top + y1) // 2), 0.5, FAINT, 1)
        return
    bin_width = 0.005
    low = math.floor(float(np.percentile(values, 0.5)) / bin_width) * bin_width
    high = max(math.ceil(float(np.percentile(values, 99.5)) / bin_width) * bin_width, low + 10 * bin_width)
    counts, edges = np.histogram(values, bins=np.linspace(low, high, int(round((high - low) / bin_width)) + 1))
    peak = max(int(counts.max()), 1)
    width = (x1 - x0) / len(counts)
    for i, count in enumerate(counts):
        if count:
            left, right = int(round(x0 + i * width)) + 1, int(round(x0 + (i + 1) * width)) - 1
            cv2.rectangle(image, (left, int(round(y1 - (y1 - top - 4) * count / peak))), (max(left, right), y1 - 1),
                          FULL_COLOUR, -1)
    step = max(1, math.ceil(len(counts) / 8))
    for i in range(0, len(edges), step):
        _text(image, f"{edges[i]:.3g}", (int(x0 + i * width) - 6, y1 + 16), 0.4, FAINT, 1)
    _text(image, f"max {peak}", (x1 - 70, top + 16), 0.4, FAINT, 1)


def _group_colour(name: str) -> tuple[int, int, int]:
    if name in GROUP_COLOURS:
        return GROUP_COLOURS[name]
    return OTHER_GROUPS[(int(name[1:]) - 1) % len(OTHER_GROUPS)] if name[1:].isdigit() else FAINT


def _strip(image, top: int, sequence: dict[str, Any]) -> None:
    """Consecutive droplets of the steady window as bars coloured (and sized) by group, rows of 100."""
    import cv2

    strip = sequence.get("strip") or []
    x0, x1 = LEFT, WIDTH - RIGHT
    _text(image, f"(g) {len(strip)} consecutive droplets of the steady window, by size group", (x0, top - 10), 0.5, INK, 1)
    x = x1
    for group in reversed(sequence.get("groups") or []):
        x -= 90
        cv2.rectangle(image, (x, top - 22), (x + 14, top - 10), _group_colour(group["name"]), -1)
        _text(image, f"{group['name']} {group['length_px'] or 0:.1f} px", (x + 18, top - 11), 0.4, INK, 1)
    if not strip:
        _text(image, "no droplets", ((x0 + x1) // 2 - 40, top + 30), 0.5, FAINT, 1)
        return
    per_row, row_height = 100, 34
    width = (x1 - x0) / per_row
    names = [g["name"] for g in sequence.get("groups") or []]
    for i, name in enumerate(strip):
        row, column = divmod(i, per_row)
        y = top + row * (row_height + 10)
        left = int(round(x0 + column * width))
        tall = 0.45 + 0.55 * (names.index(name) + 1) / len(names) if name in names else 1.0
        cv2.rectangle(image, (left + 1, y + int(row_height * (1 - tall))),
                      (max(left + 1, int(round(x0 + (column + 1) * width)) - 2), y + row_height),
                      _group_colour(name), -1)


def _length_histogram(image, box, tracks: list[dict[str, Any]], sequence: dict[str, Any]) -> None:
    """The lengths along the channel in 0.5 px bins, each bar split by size group, with each group's median."""
    import cv2

    from admet.core.full_analysis import track_length

    x0, top, x1, y1 = box
    _text(image, "(e) length along the channel, px, by size group", (x0, top - 8), 0.5, INK, 1)
    cv2.rectangle(image, (x0, top), (x1, y1), FAINT, 1)
    groups = sequence.get("groups") or []
    lengths = np.array([v for v in (track_length(t) for t in tracks) if v is not None])
    if not len(lengths) or not groups:
        _text(image, "no droplets", ((x0 + x1) // 2 - 40, (top + y1) // 2), 0.5, FAINT, 1)
        return
    modes = np.array([g["mode_px"] for g in groups])
    labels = np.argmin(np.abs(lengths[:, None] - modes[None, :]), axis=1)
    low = math.floor(float(np.percentile(lengths, 0.5)))
    high = max(math.ceil(float(np.percentile(lengths, 99.5))), low + 1)
    edges = np.arange(low, high + 0.5, 0.5)
    counts = np.array([np.histogram(lengths[labels == g], bins=edges)[0] for g in range(len(groups))])
    peak = max(int(counts.sum(axis=0).max()), 1)
    width = (x1 - x0) / (len(edges) - 1)
    scale = (y1 - top - 24) / peak
    for i in range(len(edges) - 1):
        base = y1 - 1
        left, right = int(round(x0 + i * width)) + 1, int(round(x0 + (i + 1) * width)) - 1
        for g, group in enumerate(groups):
            if counts[g, i]:
                height = max(1, int(round(counts[g, i] * scale)))
                cv2.rectangle(image, (left, base - height), (max(left, right), base), _group_colour(group["name"]), -1)
                base -= height
    for group in groups:
        if group["length_px"] is not None and low <= group["length_px"] <= high:
            x = int(round(x0 + (group["length_px"] - low) / (high - low) * (x1 - x0)))
            cv2.line(image, (x, top + 20), (x, y1 - 2), INK, 1, cv2.LINE_AA)
            _text(image, f"{group['name']} {group['length_px']:.1f}", (x - 20, top + 15), 0.4, INK, 1)
    step = max(1, math.ceil((high - low) / 8))
    for value in range(low, high + 1, step):
        _text(image, f"{value:g}", (int(x0 + (value - low) / (high - low) * (x1 - x0)) - 6, y1 + 16), 0.4, FAINT, 1)


def _sequence_lines(sequence: dict[str, Any]) -> list[str]:
    groups = sequence.get("groups") or []
    if not groups:
        return ["size groups: no droplets"]

    def value(number: Any, digits: int = 2) -> str:
        return "-" if number is None else f"{number:.{digits}f}"

    lines = [f"size groups ({len(groups)}{', uniform' if sequence['uniform'] else ''}) in the steady window:"]
    lines += [f"  {g['name']}: {value(g['share'] * 100 if g['share'] is not None else None, 0)}%,"
              f" {value(g['length_px'], 1)} px, {value(g['speed_mm_s'], 0)} mm/s, {value(g['volume_nl'], 4)} nL"
              for g in groups]
    transitions = sequence.get("transitions")
    if transitions and len(groups) > 1:
        names = [g["name"] for g in groups]
        lines.append("  next:    " + "".join(f"{n:>6}" for n in names))
        lines += [f"  after {a:<3}" + "".join(f"{transitions['from_to'][a][b]:6.2f}" for b in names) for a in names]
        lines.append("  random   " + "".join(f"{transitions['if_random'][b]:6.2f}" for b in names))
        lines.append(f"  chi2 {value(transitions['chi_square'], 0)} ({transitions['dof']} dof),"
                     f" repeats {value(transitions['repeat_ratio'])} x random")
    lines.append(f"alternation index {value(sequence.get('alternation_index'))} (droplets in an S-L pair)")
    top = sequence.get("top_sequences") or []
    if top and len(groups) > 1:
        lines.append("commonest 4: " + ", ".join(f"{t['sequence']} {t['share'] * 100:.0f}%" for t in top[:3]))
        if top[3:]:
            lines.append("             " + ", ".join(f"{t['sequence']} {t['share'] * 100:.0f}%" for t in top[3:]))
    ratio = sequence.get("s_plus_l_over_2m")
    if ratio:
        lines.append(f"(S+L) / 2M: volume {value(ratio['volume'], 3)}, length {value(ratio['length'], 3)}")
    return lines


def _summary_text(image, origin, summary: dict[str, Any], notes: list[str],
                  sequence: dict[str, Any] | None = None, channel_width_um: float | None = None) -> None:
    steady = summary["steady"]
    qc = steady["live_qc"]

    def value(number: Any, digits: int = 1) -> str:
        return "-" if number is None else f"{number:.{digits}f}"

    lines = [(f"steady window {steady['start_s']:g}-{steady['end_s']:g} s (rate within "
              f"{steady['tolerance_percent']:g}% of its median)") if steady["found"]
             else "no steady window: the whole recording", ""]
    lines += [f"full: {steady['droplets']} droplets, {value(steady['rate_hz'])} Hz",
              f"  L {value(steady['length_um'])} um, W {value(steady['width_um'])} um, "
              f"L/w {value(steady['l_over_w'], 3)} (w = {value(channel_width_um, 0)} um)",
              f"  CV of L {value(steady['cv_length_percent'], 2)} %, phi {value(steady['phi'], 3)}",
              f"  projected diameter {value(steady['projected_diameter_um'])} um",
              f"  volume (sensor-based: water flow / rate, unverified) {value(steady['volume_sensor_nl'], 3)} nL",
              f"live QC: {qc['rows']} rows, {value(qc['rate_hz'])} Hz, L/w {value(qc['l_over_w'], 3)},"
              f" CV of L {value(qc['cv_length_percent'], 2)} %", ""]
    lines += [f"whole: {summary['droplets']} droplets in {summary['duration_s']:g} s, {value(summary['rate_hz'])} Hz,"
              f" L/w {value(summary['l_over_w'], 3)}, CV of L {value(summary['cv_length_percent'], 2)} %", *notes]
    if sequence is not None:
        lines += ["", *_sequence_lines(sequence)]
    x, y = origin
    for i, line in enumerate(lines):
        _text(image, line, (x, y + 17 * i), 0.43, INK, 1)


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
        + [s["y"] - s["half"] for s in series if s["half"] is not None] \
        + [s[key] for s in series for key in ("lo", "hi") if s.get(key) is not None]
    low, high = _limits(values, clip)
    for tick in _ticks(low, high):
        y = _y(tick, low, high, top, height)
        cv2.line(image, (x0 + 1, y), (x1 - 1, y), GRID_LINE, 1)
        _text(image, f"{tick:g}", (x0 - 8 - 8 * len(f"{tick:g}"), y + 4), 0.4, FAINT, 1)
    cv2.rectangle(image, (x0, top), (x1, y1), FAINT, 1)
    for s in series:
        if s["half"] is not None or s.get("lo") is not None:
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

    above, below = (s["hi"], s["lo"]) if s.get("lo") is not None else (s["y"] + s["half"], s["y"] - s["half"])
    upper = _points(s, above, span, low, high, top, height)
    lower = _points(s, below, span, low, high, top, height)
    if len(upper) < 2:
        return
    overlay = image.copy()
    cv2.fillPoly(overlay, [np.vstack([upper, lower[::-1]])], s["colour"])
    cv2.addWeighted(overlay, 0.18, image, 0.82, 0, dst=image)


def _text(image, text, origin, scale, colour, thickness) -> None:
    import cv2

    if text:
        cv2.putText(image, str(text), (int(origin[0]), int(origin[1])), FONT, scale, colour, thickness, cv2.LINE_AA)
