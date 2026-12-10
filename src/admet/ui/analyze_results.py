"""Stored analysis results, summarised per file for the Results stage, and their export."""

from __future__ import annotations

import csv
import html
import io
import json
import math
import random
import sqlite3
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from statistics import mean, median, pstdev
from typing import Any, Callable, Sequence

import numpy as np

from admet.core import rundb
from admet.core.droplets import CHANNEL_WIDTH_UM, flow_volume_nl, plug_volume_nl
from admet.core.droplets import dispersed_flow_ul_min, expected_rate_hz  # noqa: F401  (analyze's names for them)
from admet.engines.acquisition.fluidics.config import FLUIDIC_CHANNEL_LABELS
from admet.engines.opencv.blur import blur_px
from admet.ui import theme
from admet.ui.analyze_filters import apply_filters, filter_report, filter_settings, object_properties, report_text
from admet.ui.series_style import SeriesStyle, series_styles

SUMMARY = "summary.json"               # beside rows.jsonl: the filters the summary was last made with, and what they did


@dataclass(frozen=True)
class StoredResult:
    """One source's stored analysis: where its rows and summary are, and what it was analysed as."""

    source_path: Path
    engine: str
    sample_id: str
    result_dir: Path
    metadata: dict[str, Any]           # result.json: the summary, when it was analysed, the settings it ran with
    run: str = ""                      # the run folder the source came from, if any
    replicate: int | None = None       # which replicate of its run the source is, if any
    condition: str = ""                      # the generation condition of the source, if any
    summary: dict[str, Any] = field(default_factory=dict)   # summary.json: the filters last applied and their report

    @property
    def rows_path(self) -> Path:
        return self.result_dir / "rows.jsonl"

    @property
    def summary_path(self) -> Path:
        return self.result_dir / SUMMARY

    @property
    def applied_filters(self) -> dict[str, Any] | None:
        """The filters the summary was last made with; None when no summary was made yet."""
        filters = self.summary.get("filters") if self.summary else None
        return filter_settings(filters) if isinstance(filters, dict) else None

    @property
    def settings(self) -> dict[str, Any]:
        settings = self.metadata.get("settings")
        return dict(settings) if isinstance(settings, dict) else {}

    @property
    def analyzed_at(self) -> str:
        return str(self.metadata.get("analyzed_at") or "")

    @property
    def file_id(self) -> str:
        return str(self.metadata.get("file_id") or self.result_dir.name)

    @property
    def run_name(self) -> str:
        return Path(self.run).name if self.run else ""


@dataclass(frozen=True)
class FileResult:
    """One file's stored analysis: the numbers the Results stage shows and plots.

    Distributions hold one value per droplet (the median over the frames it was seen
    in), so a droplet seen for forty frames counts once, like one seen for four. A video's
    droplet size is L/w, its length along the channel over the channel's width: droplets
    fill the channel's width and only lengthen. The diameters are the projected ones, the
    circle of the droplet's area; an image folder's are its droplets' own.
    """

    run: str                         # the run folder's name the file came from, empty for a loose file
    sample_id: str
    engine: str
    source_path: str
    file_id: str
    analyzed_at: str
    settings: dict[str, Any]
    fps: float
    scale: float                     # µm per px
    frames: int
    droplets: int
    rate_hz: float
    speed_mm_s: float
    replicate: int | None = None                           # which replicate of its run the file is, if any
    condition: str = ""                                          # the file's generation condition, if any
    rate_note: str = ""                                    # how the rate was had, when not from the gate
    expected_hz: float = 0.0                               # from the dispersed flow and the droplet size
    dispersed_ul_min: float = 0.0
    arrivals_s: tuple[float, ...] = ()                     # each droplet's first sighting, s from the first frame
    diameters: tuple[float, ...] = ()                      # µm, projected
    channel_width_um: float = 0.0                          # the w of L/w
    lengths: tuple[float, ...] = ()                        # µm along the channel, a video's droplets
    widths: tuple[float, ...] = ()                         # µm across it
    volumes_nl: tuple[float, ...] = ()                     # the plug of each droplet's length and width
    areas: tuple[float, ...] = ()                          # µm²
    periods_s: tuple[float, ...] = ()                      # between one droplet's arrival and the next
    speeds_mm_s: tuple[float, ...] = ()
    detections: tuple[tuple[float, float, float, float], ...] = ()   # frame, x px, y px, area µm²
    timed_diameters: tuple[tuple[float, float], ...] = ()            # s from the first frame, µm, per tracked droplet
    timed_lengths: tuple[tuple[float, float], ...] = ()              # s from the first frame, L µm, per tracked droplet
    spans: tuple[tuple[float, float, float], ...] = ()               # droplet id, first frame, last frame
    inclusion_counts: tuple[int, ...] = ()
    # One per droplet kept: droplet id, frame (the first it was seen in, or its image), projected diameter µm,
    # area µm², centroid x and y µm, inclusions (None where the engine has none or they are not shown),
    # then a video droplet's length and width µm, L/w and plug volume nL (None for an image's).
    droplet_rows: tuple[tuple, ...] = ()
    filters: dict[str, Any] = field(default_factory=dict)        # the filters applied, as kept; empty when none were
    filter_report: dict[str, Any] = field(default_factory=dict)  # what they did: kept, excluded, per filter what it removed
    sizes_all: tuple[float, ...] = ()                            # every object's size, µm, before the filters

    @property
    def protocol(self) -> str:
        """The run's tag or protocol, from its folder's name."""
        name = self.run
        return name[16:] if len(name) > 16 and name[8] == "_" and name[:8].isdigit() and name[9:15].isdigit() else name

    @property
    def run_time(self) -> str:
        name = self.run
        if len(name) >= 15 and name[8] == "_" and name[:8].isdigit() and name[9:15].isdigit():
            return f"{name[:4]}-{name[4:6]}-{name[6:8]} {name[9:11]}:{name[11:13]}"
        return ""

    @property
    def mean_diameter(self) -> float:
        return mean(self.diameters) if self.diameters else 0.0

    @property
    def std_diameter(self) -> float:
        return pstdev(self.diameters) if len(self.diameters) > 1 else 0.0

    @property
    def cv_percent(self) -> float:
        return self.std_diameter / self.mean_diameter * 100.0 if self.mean_diameter else 0.0

    @property
    def l_over_w(self) -> tuple[float, ...]:
        return tuple(length / self.channel_width_um for length in self.lengths) if self.channel_width_um else ()

    @property
    def mean_l_over_w(self) -> float:
        return mean(self.l_over_w) if self.l_over_w else 0.0

    @property
    def median_l_over_w(self) -> float:
        """The main mode's size: the median L/w of the droplets the filters kept."""
        return median(self.l_over_w) if self.l_over_w else 0.0

    @property
    def median_diameter(self) -> float:
        return median(self.diameters) if self.diameters else 0.0

    @property
    def excluded_text(self) -> str:
        """What the filters left out, in one line; empty when nothing was."""
        return report_text(self.filter_report)

    @property
    def sizes(self) -> tuple[float, ...]:
        """The kept objects' sizes: L for a video's droplets, the diameter for an image's."""
        return self.lengths if self.engine != "cellpose" else self.diameters

    @property
    def std_l_over_w(self) -> float:
        return pstdev(self.l_over_w) if len(self.l_over_w) > 1 else 0.0

    @property
    def mean_length(self) -> float:
        return mean(self.lengths) if self.lengths else 0.0

    @property
    def std_length(self) -> float:
        return pstdev(self.lengths) if len(self.lengths) > 1 else 0.0

    @property
    def cv_length_percent(self) -> float:
        return self.std_length / self.mean_length * 100.0 if self.mean_length else 0.0

    @property
    def mean_width(self) -> float:
        return mean(self.widths) if self.widths else 0.0

    @property
    def size_cv_percent(self) -> float | None:
        """The spread of the droplets' size: of L for a video, of the diameter for an image folder; None without sizes."""
        if self.engine == "cellpose":
            return self.cv_percent if self.diameters else None
        return self.cv_length_percent if self.lengths else None

    @property
    def volume_nl(self) -> float:
        """The median droplet's volume as a plug of its length and width, nL."""
        return median(self.volumes_nl) if self.volumes_nl else 0.0

    @property
    def flow_volume_nl(self) -> float:
        """The volume per droplet the flow says, the dispersed flow over the rate, nL; 0 without the flows."""
        return flow_volume_nl(self.dispersed_ul_min, self.rate_hz)

    @property
    def mean_area(self) -> float:
        return mean(self.areas) if self.areas else 0.0

    @property
    def std_area(self) -> float:
        return pstdev(self.areas) if len(self.areas) > 1 else 0.0

    @property
    def inclusions(self) -> int:
        return sum(self.inclusion_counts)


def load_stored_result(result_dir: Path, *, source_path: Path, engine: str, sample_id: str,
                       run: str = "", replicate: int | None = None, condition: str = "") -> StoredResult | None:
    """The stored analysis in a results folder, if the folder holds a finished one."""
    result_dir = Path(result_dir)
    if not (result_dir / "result.json").is_file() or not (result_dir / "rows.jsonl").is_file():
        return None
    try:
        metadata = json.loads((result_dir / "result.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(metadata, dict):
        return None
    return StoredResult(source_path=Path(source_path), engine=engine, sample_id=sample_id, result_dir=result_dir,
                        metadata=metadata, run=run, replicate=replicate, condition=condition,
                        summary=read_summary(result_dir))


def read_summary(result_dir: Path) -> dict[str, Any]:
    """The summary kept beside a result's rows, empty when none was made yet."""
    try:
        loaded = json.loads((Path(result_dir) / SUMMARY).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_summary(result_dir: Path, result: FileResult) -> dict[str, Any]:
    """Keep a result's summary beside its rows: the filters it was made with and what they did, so the next
    read tells whether they changed since. Detection is never run for this."""
    from admet.core.files import write_atomic

    summary = {"computed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
               "filters": dict(result.filters), "report": dict(result.filter_report), "droplets": result.droplets,
               "median": result.median_l_over_w if result.lengths else result.median_diameter,
               "cv_pct": result.size_cv_percent}
    write_atomic(Path(result_dir) / SUMMARY, json.dumps(summary, indent=2, default=str) + "\n")
    return summary


def stale_window(metadata: dict[str, Any]) -> bool:
    """A video result made before the window was applied when read, with a window baked in: its
    droplets near the ends were never written, so it serves no other window and is run again."""
    settings = metadata.get("settings") if isinstance(metadata.get("settings"), dict) else {}
    return metadata.get("window") != "whole" and bool(settings.get("skip_left_pct") or settings.get("skip_right_pct"))


def iter_rows(path: Path, *, limit: int | None = None):
    """The rows of a rows file one at a time: a recording's rows run into the hundreds of thousands."""
    path = Path(path)
    if not path.is_file():
        return
    count = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if limit is not None and count >= limit:
                return
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                count += 1
                yield value


def read_rows(path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    return list(iter_rows(path, limit=limit))


PLOT_POINTS = 6000      # detections kept per file for the plots: a uniform sample, not the first ones


def file_results(stored: StoredResult, rows, corrections: dict[tuple[str, str], dict[str, Any]] | None = None,
                 scales: dict[tuple[str, str], tuple[float, float]] | None = None,
                 settings: dict[tuple[str, str], dict[str, Any]] | None = None,
                 filters: dict[tuple[str, str], dict[str, Any] | None] | None = None) -> list[FileResult]:
    """The source's result from its stored rows, in one pass: distributions per droplet, rate and speed.

    CORRECTIONS, by (engine, source path), are what the user changed by hand on imaging droplets:
    a droplet switched off is left out, an inclusion count is taken as corrected. SCALES, by the
    same key, are the µm per px and fps to read the rows with: the engine measures in pixels and
    frames, so changing either needs no new run. SETTINGS, by the same key, are the file's
    read-time settings: for a video the window (skip left and right, % of the width) and the gate
    (% of the width), which choose among the droplets the whole-width run found and where they are
    counted, and the blur (exposure, camera rate, share) its outlines are unblurred by; for an image folder the frame limit (the first frames only) and whether inclusions
    are shown. FILTERS, by the same key, are the plain ranges every object is judged by once all are read
    (see analyze_filters): an excluded object leaves the distributions and is reported under the filter
    that excluded it; a file with no filters (None) keeps every object. Rows are grouped by the file id
    they carry, so a rows file holding more than one file (as none written now does) still gives one
    result each.
    """
    source = str(stored.source_path)
    files: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = _row_key(row)
        kind = row.get("kind")
        acc = files.get(key)
        if acc is None:
            file_filters = (filters or {}).get((stored.engine, source))
            acc = files[key] = {"context": {}, "per_droplet": {}, "loose": [], "points": [],
                                "seen": 0, "frames": set(), "um": False,
                                "job": stored.metadata, "source": source, "rng": random.Random(0),
                                "fixes": (corrections or {}).get((stored.engine, source), {}),
                                "scale": tuple((scales or {}).get((stored.engine, source), (0.0, 0.0))),
                                "read": dict((settings or {}).get((stored.engine, source), {})),
                                "filters": filter_settings(file_filters) if isinstance(file_filters, dict) else None,
                                "width": None, "height": None, "frames_kept": [], "smear_px": 0.0, "blur_px": 0.0}
            acc["margin"] = acc["filters"]["edge_margin_px"] if acc["filters"] else 2.0
        if kind == "run_context":
            acc["context"] = _values(row)
            acc["width"] = _num(acc["context"].get("frame_width"))
            acc["height"] = _num(acc["context"].get("frame_height"))
            acc["smear_px"] = blur_px(_num(acc["context"].get("speed_px_frame")),
                                      _num(acc["read"].get("exposure_us")), _num(acc["read"].get("camera_fps")))
            acc["blur_px"] = acc["smear_px"] * max(_num(acc["read"].get("blur_share")) or 0.0, 0.0)
            continue
        if kind not in {"detection", "droplet", "track"}:
            continue
        values = _values(row)
        frame = _num(values.get("frame"))
        if not _within_read_settings(acc, kind, values, frame):
            continue
        if frame is not None:
            acc["frames"].add(int(frame))
        fix = acc["fixes"].get(correction_key(frame, values.get("droplet_id"))) if kind == "droplet" and acc["fixes"] \
            else None
        if fix and fix.get("disabled"):
            continue
        # Pixels first, so the scale of the day applies; µm only when the row has nothing else.
        diameter = _num(values.get("diameter_px", values.get("equivalent_diameter", values.get("diameter"))))
        area = _num(values.get("area_px", values.get("area")))
        if diameter is None and area is None:
            diameter, area = _num(values.get("diameter_um")), _num(values.get("area_um2"))
            if diameter is not None or area is not None:
                acc["um"] = True
        elif kind == "detection" and area and acc["blur_px"]:
            area = unblurred_area(area, _num(values.get("bbox_height")) or 0.0, acc["blur_px"])
            diameter = 2 * math.sqrt(area / math.pi)
        cx = _num(values.get("centroid_x", values.get("center_x")))
        cy = _num(values.get("centroid_y", values.get("center_y")))
        if frame is not None and cx is not None and cy is not None:
            _reservoir(acc, (frame, round(cx, 1), round(cy, 1), area or 0.0))
        # A "droplet" row is one droplet in one image; its id only counts within that image,
        # so it is not followed across frames the way a tracked detection is.
        droplet_id = None if kind == "droplet" else _num(
            values.get("droplet_id") if values.get("droplet_id") is not None else values.get("track_id"))
        if droplet_id is None:
            if diameter or area:
                acc["loose"].append({"frame": frame, "d": diameter, "a": area, "cx": cx, "cy": cy, "kind": kind,
                                     "inclusions": corrected_inclusions(values, fix), "values": values})
            continue
        entry = acc["per_droplet"].setdefault(int(droplet_id), {"d": [], "a": [], "f": [], "x": [], "cx": [], "cy": [],
                                                                "l": [], "w": [], "shape": [], "cut": []})
        length, height = _num(values.get("length_subpx")), _num(values.get("height_subpx"))
        if kind == "detection" and length and height:
            # Along the flow (x) the streak is taken off, as it is off the area; across, the droplet is as seen.
            entry["l"].append(max(length - acc["blur_px"], 0.0))
            entry["w"].append(height)
        if diameter:
            entry["d"].append(diameter)
        if area:
            entry["a"].append(area)
        if frame is not None:
            entry["f"].append(frame)
            entry["x"].append(cx or 0.0)
        if cx is not None and cy is not None:
            entry["cx"].append(cx)
            entry["cy"].append(cy)
        if kind == "detection":                        # what the filters judge a droplet by, per sighting
            entry["shape"].append((_num(values.get("circularity")), _num(values.get("solidity")),
                                   _ratio(values.get("interior_mean"), values.get("background_mean"))))
            entry["cut"].append(_cut_flag(values, acc["width"], acc["margin"]))
    return [_finish(stored, key, acc) for key, acc in sorted(files.items())]


def _ratio(above: Any, below: Any) -> float | None:
    numerator, denominator = _num(above), _num(below)
    return numerator / denominator if numerator is not None and denominator else None


def _cut_flag(values: dict[str, Any], width: float | None, margin: float) -> bool | None:
    """Whether a video detection touches the frame's left or right edge; None without a box or a width."""
    x, w = _num(values.get("bbox_x")), _num(values.get("bbox_width"))
    if x is None or w is None or not width:
        return None
    return x <= margin or x + w >= width - margin


def _filtered(acc: dict[str, Any], engine: str, scale: float, channel: float) -> tuple[dict, list, dict, dict, list]:
    """The filters on the file's objects: the tracked droplets and the loose objects kept, the filters as
    applied, their report and every object's size; without filters everything is kept."""
    per_droplet, loose, filters = acc["per_droplet"], acc["loose"], acc["filters"]
    frame = (int(acc["width"]), int(acc["height"] or 0)) if acc["width"] else None
    margin = acc["margin"]
    ids = sorted(per_droplet)
    objects = [_tracked_properties(per_droplet[droplet_id], acc["um"], scale, engine, channel) for droplet_id in ids]
    for item in loose:
        values = item["values"]
        own = (int(_num(values.get("image_width")) or 0), int(_num(values.get("image_height")) or 0))
        objects.append(object_properties(values, scale=scale, engine=engine, frame=own if own[0] else frame,
                                         channel_um=channel, blur_px=acc["blur_px"], margin_px=margin))
    sizes = [o["size"] for o in objects if o.get("size")]
    if filters is None:
        return per_droplet, loose, {}, {}, sizes
    outcomes = apply_filters(objects, filters)
    kept = {droplet_id: per_droplet[droplet_id] for droplet_id, why in zip(ids, outcomes) if why is None}
    kept_loose = [item for item, why in zip(loose, outcomes[len(ids):]) if why is None]
    return kept, kept_loose, filters, filter_report(objects, outcomes, filters), sizes


def _tracked_properties(entry: dict[str, Any], in_um: bool, scale: float, engine: str, channel: float) -> dict[str, Any]:
    """A followed droplet as one object: the medians over its sightings; cut when most of them were."""
    shapes = [s for s in entry["shape"] if s is not None]
    values = {("diameter_um" if in_um else "equivalent_diameter"): median(entry["d"]) if entry["d"] else None,
              ("area_um2" if in_um else "area"): median(entry["a"]) if entry["a"] else None,
              "length_subpx": median(entry["l"]) if entry["l"] else None,
              "height_subpx": median(entry["w"]) if entry["w"] else None,
              "centroid_x": mean(entry["cx"]) if entry["cx"] else None,
              "centroid_y": mean(entry["cy"]) if entry["cy"] else None}
    for index, key in enumerate(("circularity", "solidity")):
        known = [s[index] for s in shapes if s[index] is not None]
        values[key] = median(known) if known else None
    brightness = [s[2] for s in shapes if s[2] is not None]
    if brightness:
        values["interior_mean"], values["background_mean"] = median(brightness), 1.0
    props = object_properties(values, scale=scale, engine=engine, channel_um=channel)
    cuts = [flag for flag in entry["cut"] if flag is not None]
    props["cut"] = sum(cuts) > len(cuts) / 2 if cuts else None
    return props


def _within_read_settings(acc: dict[str, Any], kind: str, values: dict[str, Any], frame: float | None) -> bool:
    """Whether a row is taken under the file's read-time settings: inside the window, within the frame limit."""
    read = acc["read"]
    if kind == "detection" and acc["width"]:
        left, right = float(read.get("skip_left_pct") or 0.0), float(read.get("skip_right_pct") or 0.0)
        if left or right:
            width = acc["width"]
            low, high = round(width * left / 100), width - round(width * right / 100)
            if low >= high:
                low, high = 0, width
            x, w = _num(values.get("bbox_x")), _num(values.get("bbox_width"))
            if x is not None and w is not None and not (x > low and x + w < high):
                return False
    if kind == "droplet" and frame is not None:
        limit = int(read.get("frame_limit") or 0)
        if limit:
            kept = acc["frames_kept"]                     # the rows come frame by frame, in order
            if int(frame) not in kept:
                if len(kept) >= limit:
                    return False
                kept.append(int(frame))
    return True


def gate_crossings(per_droplet: dict[int, dict[str, list]], gate_x: float) -> list[float]:
    """When each followed droplet passed the gate, in frames to a fraction, as the tracker counts them."""
    crossings = []
    for entry in per_droplet.values():
        order = sorted(range(len(entry["f"])), key=lambda i: entry["f"][i])
        previous: tuple[float, float] | None = None
        for i in order:
            frame, x = entry["f"][i], entry["x"][i]
            if previous is not None and (previous[1] < gate_x) != (x < gate_x) and x != previous[1]:
                crossings.append(frame - (x - gate_x) / (x - previous[1]) * (frame - previous[0]))
            previous = (frame, x)
    return sorted(crossings)


def _reservoir(acc: dict[str, Any], point: tuple[float, float, float, float]) -> None:
    """Keep PLOT_POINTS detections spread evenly over the file, whatever its length."""
    acc["seen"] += 1
    if len(acc["points"]) < PLOT_POINTS:
        acc["points"].append(point)
        return
    slot = acc["rng"].randrange(acc["seen"])
    if slot < PLOT_POINTS:
        acc["points"][slot] = point


def unblurred_area(area: float, height: float, blur: float) -> float:
    """A droplet's area in px² without the streak it drew along the flow (x) while the shutter was open:
    what is seen is the droplet swept BLUR px along x, which adds BLUR × its height across the flow, the
    height itself unchanged. BLUR is the outline's growth, the smear times the share that passed the
    threshold (see admet.engines.opencv.blur)."""
    return max(area - blur * max(height, 0.0), 0.0)


def unsquashed_diameter(footprint_um: float, height_um: float) -> float:
    """The diameter a droplet had before a slide lower than it flattened it: the sphere of the same
    volume as a disc of that footprint, HEIGHT thick, with a rounded rim of half that height. A
    droplet no wider than the slide is as seen."""
    footprint, height = float(footprint_um), float(height_um)
    if height <= 0 or footprint <= height:
        return footprint
    rim = height / 2                                  # the rim is a half-torus of this tube radius
    flat = footprint / 2 - rim                        # around a flat middle of this radius
    volume = math.pi * (2 * rim * flat * flat + math.pi * rim * rim * flat + 4 / 3 * rim ** 3)
    return (6 * volume / math.pi) ** (1 / 3)


def _finish(stored: StoredResult, key: tuple[str, str], acc: dict[str, Any]) -> FileResult:
    engine = stored.engine or key[0]
    job, context = acc["job"], acc["context"]
    analysis = _as_dict(context.get("analysis"))
    meta = _as_dict(job)                                  # result.json: the summary the engine returned
    scale = acc["scale"][0] or _num(analysis.get("microns_per_pixel")) or 1.0
    fps = acc["scale"][1] or _num(analysis.get("fps")) or 0.0
    to_um = 1.0 if acc["um"] else scale                  # engine rows in px are scaled; µm rows are kept
    slide = _num(acc["read"].get("slide_height_um")) or 0.0
    channel = (_num(acc["read"].get("channel_width_um")) or _num(analysis.get("channel_width_um"))
               or CHANNEL_WIDTH_UM) if engine != "cellpose" else 0.0
    per_droplet, loose, filters, report, sizes_all = _filtered(acc, engine, scale, channel)
    diameters = [median(e["d"]) * to_um for e in per_droplet.values() if e["d"]] \
        + [item["d"] * to_um for item in loose if item["d"]]
    areas = [median(e["a"]) * to_um * to_um for e in per_droplet.values() if e["a"]] \
        + [item["a"] * to_um * to_um for item in loose if item["a"]]
    if engine == "cellpose" and slide > 0:          # imaged in a slide lower than the droplets: unsquashed
        diameters = [unsquashed_diameter(d, slide) for d in diameters]
    sized = [e for e in per_droplet.values() if e["l"]]
    lengths = [median(e["l"]) * scale for e in sized]
    widths = [median(e["w"]) * scale for e in sized]
    volumes = [plug_volume_nl(length, width, channel) for length, width in zip(lengths, widths)]
    droplet_rows = _droplet_rows(per_droplet, loose, acc["read"], engine, to_um, scale, slide, channel)
    spans: list[tuple[float, float, float]] = []
    arrivals: list[float] = []
    speeds: list[float] = []
    timed: list[tuple[float, float]] = []                 # (first frame, diameter) per tracked droplet
    timed_lengths: list[tuple[float, float]] = []         # (first frame, length) per tracked droplet
    for droplet_id, entry in sorted(per_droplet.items()):
        if not entry["f"]:
            continue
        order = sorted(range(len(entry["f"])), key=lambda i: entry["f"][i])
        first, last = entry["f"][order[0]], entry["f"][order[-1]]
        spans.append((float(droplet_id), first, last))
        arrivals.append(first)
        if entry["d"]:
            timed.append((first, median(entry["d"]) * to_um))
        if entry["l"]:
            timed_lengths.append((first, median(entry["l"]) * scale))
        if last > first and fps and scale:
            travel = abs(entry["x"][order[-1]] - entry["x"][order[0]])
            speeds.append(travel / (last - first) * scale * fps / 1000.0)
    arrivals.sort()
    periods = [(b - a) / fps for a, b in zip(arrivals, arrivals[1:]) if fps and b > a]
    arrival_rate = ((len(arrivals) - 1) / ((arrivals[-1] - arrivals[0]) / fps)
                    if fps and len(arrivals) > 1 and arrivals[-1] > arrivals[0] else 0.0)
    generation = _as_dict(context.get("generation"))
    crossings = int(_num(generation.get("crossings")) or 0)
    period_frames = _num(generation.get("period_frames")) or 0.0
    # Read with a window or a frame limit, the droplets are the ones kept, not the run's total.
    filtered = any(acc["read"].get(key) for key in ("skip_left_pct", "skip_right_pct", "frame_limit"))
    gate_pct = _num(acc["read"].get("gate_pct"))
    if acc["width"] and gate_pct is not None and 0 < gate_pct < 100:
        # The gate of the day, counted over the stored tracks: no new run for a moved gate.
        passed = gate_crossings(per_droplet, acc["width"] * gate_pct / 100)
        gaps = [b - a for a, b in zip(passed, passed[1:])]
        crossings, period_frames = len(passed), (mean(gaps) if gaps else 0.0)
        if generation.get("method") != "spacing":
            generation = {**generation, "rate_hz": None}
    gate_rate = (fps / period_frames if fps and period_frames else
                 _num(generation.get("rate_hz")) or _num(meta.get("frequency_hz")) or _num(context.get("frequency_hz")))
    rate_note = ""
    method = str(generation.get("method") or "")
    if gate_rate and (method == "spacing" or crossings >= len(arrivals) / 2 or not arrival_rate):
        rate = gate_rate
        rate_note = "speed over spacing" if method == "spacing" else ""
    elif arrival_rate:
        # The gate saw too few of the droplets to be trusted (it sits where tracks start or end):
        # the rate is then droplets seen per second of analysed video.
        rate = arrival_rate
        rate_note = f"from arrivals; gate saw {crossings} of {len(arrivals)}" if gate_rate else "from arrivals"
    else:
        rate = 1.0 / mean(periods) if periods else 0.0
    speed_px = _num(context.get("speed_px_frame")) or 0.0
    speed = speed_px * scale * fps / 1000.0 if speed_px and fps else (mean(speeds) if speeds else 0.0)
    dispersed = float(acc["scale"][2]) if len(acc["scale"]) > 2 and acc["scale"][2] else 0.0
    if dispersed and volumes and median(volumes) > 0:
        expected = dispersed / 60 * 1000 / median(volumes)          # the flow over the plug's volume
    else:
        expected = expected_rate_hz(dispersed, median(diameters)) if dispersed and diameters else 0.0
    analyzed_at = str(meta.get("analyzed_at") or "")
    points = sorted(acc["points"])
    counted = len(per_droplet) or len([item for item in loose if item["d"]])
    settings = _run_settings(stored, analysis, _as_dict(context.get("detection")))
    settings.update({"microns_per_pixel": scale, "fps": fps, "channel_width_um": channel} if engine != "cellpose"
                    else {"px_to_um": scale})
    if engine == "cellpose" and slide > 0:
        settings["slide_height_um"] = slide
    if acc["smear_px"]:                                   # how the outline was unblurred, to check it by
        settings.update({"exposure_us": _num(acc["read"].get("exposure_us")),
                         "camera_fps": _num(acc["read"].get("camera_fps")),
                         "speed_px_frame": round(_num(context.get("speed_px_frame")) or 0.0, 2),
                         "smear_px": round(acc["smear_px"], 2), "blur_share": _num(acc["read"].get("blur_share")),
                         "blur_px": round(acc["blur_px"], 2)})
    return FileResult(
        run=stored.run_name,
        sample_id=stored.sample_id or str(job.get("sample_id") or key[1]),
        engine=engine,
        replicate=stored.replicate,
        condition=stored.condition,
        source_path=acc["source"],
        file_id=key[1] if key[1] != "sample" else stored.file_id,
        analyzed_at=local_time(analyzed_at) if analyzed_at else "",
        settings=settings,
        fps=fps,
        scale=scale,
        frames=len(acc["frames"]),
        droplets=(counted if acc["fixes"] or filtered or report.get("excluded") else
                  int(_num(meta.get("total_droplets") or meta.get("droplet_count")) or 0) or counted),
        rate_hz=float(rate or 0.0),
        speed_mm_s=float(speed or 0.0),
        rate_note=rate_note,
        expected_hz=expected,
        dispersed_ul_min=dispersed,
        arrivals_s=tuple((a - arrivals[0]) / fps for a in arrivals) if arrivals and fps else (),
        diameters=tuple(diameters),
        channel_width_um=channel,
        lengths=tuple(lengths),
        widths=tuple(widths),
        volumes_nl=tuple(volumes),
        areas=tuple(areas),
        periods_s=tuple(periods),
        speeds_mm_s=tuple(speeds),
        detections=tuple((f, x, y, round(a * to_um * to_um, 2)) for f, x, y, a in points),
        timed_diameters=tuple(sorted(((f - arrivals[0]) / fps, d) for f, d in timed)) if arrivals and fps else (),
        timed_lengths=tuple(sorted(((f - arrivals[0]) / fps, d) for f, d in timed_lengths)) if arrivals and fps else (),
        spans=tuple(spans),
        inclusion_counts=() if acc["read"].get("detect_inclusions") is False else
        tuple(item["inclusions"] for item in loose if item["kind"] == "droplet"),
        droplet_rows=droplet_rows,
        filters=filters,
        filter_report=report,
        sizes_all=tuple(sizes_all),
    )


def _droplet_rows(per_droplet: dict[int, dict[str, Any]], loose: list[dict[str, Any]], read: dict[str, Any],
                  engine: str, to_um: float, scale: float, slide: float, channel: float) -> tuple[tuple, ...]:
    """A row per droplet kept, in µm: a tracked droplet's median size and mean centroid over its frames, with
    its length, width, L/w over CHANNEL and plug volume; an imaging droplet as found in its image
    (unsquashed when a slide height is set), numbered in order."""
    to_um_xy = scale or 1.0                            # centroids are always pixels

    def um(value: float | None, factor: float) -> float | None:
        return round(value * factor, 3) if value is not None else None

    rows = []
    for droplet_id, entry in sorted(per_droplet.items()):
        if not entry["d"] and not entry["a"]:
            continue
        length = um(median(entry["l"]), scale) if entry["l"] else None
        width = um(median(entry["w"]), scale) if entry["w"] else None
        size = ((length, width, round(length / channel, 4), round(plug_volume_nl(length, width, channel), 5))
                if length and width and channel else (None, None, None, None))
        rows.append((droplet_id, int(min(entry["f"])) if entry["f"] else None,
                     um(median(entry["d"]) if entry["d"] else None, to_um),
                     um(median(entry["a"]) if entry["a"] else None, to_um * to_um),
                     um(mean(entry["cx"]) if entry["cx"] else None, to_um_xy),
                     um(mean(entry["cy"]) if entry["cy"] else None, to_um_xy), None, *size))
    shown = read.get("detect_inclusions") is not False
    for n, item in enumerate((item for item in loose if item["kind"] == "droplet"), start=1):
        frame, diameter, area, cx, cy, inclusions = (item[key] for key in ("frame", "d", "a", "cx", "cy", "inclusions"))
        d = diameter * to_um if diameter is not None else None
        if d is not None and engine == "cellpose" and slide > 0:
            d = unsquashed_diameter(d, slide)
        rows.append((n, int(frame) if frame is not None else None, round(d, 3) if d is not None else None,
                     um(area, to_um * to_um), um(cx, to_um_xy), um(cy, to_um_xy),
                     inclusions if shown and engine == "cellpose" else None, None, None, None, None))
    return tuple(rows)


def settings_summary(settings: dict[str, Any]) -> str:
    """The settings a result was made with, in one line."""
    parts = []
    for key, label, unit in (("microns_per_pixel", "µm/px", ""), ("fps", "fps", ""),
                             ("channel_width_um", "channel", " µm"), ("k_sigma", "k", ""),
                             ("slide_height_um", "slide", " µm")):
        if settings.get(key) not in {None, ""}:
            parts.append(f"{label} {_fmt(settings[key])}{unit}")
    if settings.get("start_frame") is not None or settings.get("end_frame"):
        parts.append(f"frames {int(_num(settings.get('start_frame')) or 0)}–{_fmt(settings.get('end_frame') or '')}")
    if settings.get("roi_width") or settings.get("roi_height"):
        parts.append(f"crop {int(_num(settings.get('roi_x')) or 0)},{int(_num(settings.get('roi_y')) or 0)} "
                     f"{int(_num(settings.get('roi_width')) or 0)}×{int(_num(settings.get('roi_height')) or 0)}")
    for key, label in (("skip_left_pct", "skip left"), ("skip_right_pct", "skip right"), ("gate_pct", "gate")):
        if settings.get(key) not in {None, ""}:
            parts.append(f"{label} {_fmt(settings[key])} %")
    for key, label, unit in (("blur_px", "blur", " px"),
                             ("satellite_px", "satellite", " px"), ("min_area", "min area", " px²"),
                             ("px_to_um", "px→µm", ""), ("frame_limit", "frame limit", "")):
        if settings.get(key) not in {None, ""}:
            parts.append(f"{label} {_fmt(settings[key])}{unit}")
    return " · ".join(parts)


def correction_key(frame: Any, droplet_id: Any) -> str:
    """How a correction names one imaging droplet: its image and its number in that image."""
    return f"{int(_num(frame) or 0)}:{int(_num(droplet_id) or 0)}"


def corrected_inclusions(values: dict[str, Any], fix: dict[str, Any] | None) -> int:
    count = int(_num(values.get("inclusions")) or 0)
    return max(0, count + int(_num((fix or {}).get("inclusions")) or 0))


def corrections_summary(fixes: dict[str, Any]) -> dict[str, int]:
    """How many droplets were switched off and how many inclusions were added or removed."""
    deltas = [int(_num(fix.get("inclusions")) or 0) for fix in fixes.values() if not fix.get("disabled")]
    return {"disabled": sum(1 for fix in fixes.values() if fix.get("disabled")),
            "added": sum(d for d in deltas if d > 0), "removed": -sum(d for d in deltas if d < 0)}


# -- the per-file table ----------------------------------------------------------------

def spark(values, width: int = 72, height: int = 16, bins: int = 24) -> str:
    """A tiny histogram of the values as inline SVG; no axes, just the shape."""
    import numpy as np

    array = np.asarray(list(values), dtype=float)
    array = array[np.isfinite(array)]
    if len(array) < 2:
        return ""
    low, high = np.percentile(array, (0.5, 99.5))
    if high <= low:
        low, high = array.min() - 0.5, array.max() + 0.5
    counts, _ = np.histogram(np.clip(array, low, high), bins=bins, range=(low, high))
    top = counts.max() or 1
    bar = width / bins
    rects = "".join(
        f'<rect x="{i * bar:.1f}" y="{height - height * c / top:.1f}" width="{bar - 0.4:.1f}" '
        f'height="{height * c / top:.1f}"/>'
        for i, c in enumerate(counts) if c)
    return f'<svg class="spark" width="{width}" height="{height}">{rects}</svg>'


@dataclass(frozen=True)
class LiveQC:
    """What the rig measured while a video was recorded: the QC rows of its run's timeline for that video."""

    rate_hz: float                   # the median over the bursts
    rate_half: float                 # the last burst's half interval
    diameter: float
    diameter_half: float
    diameter_unit: str
    cv_percent: float                # the last burst's, the one over the whole recording
    cv_half: float
    count: float                     # droplets made, as counted live
    bursts: int
    state: str
    run: str = ""                    # the run folder's name
    source_path: str = ""
    sample_id: str = ""              # the file's, given by the view
    replicate: int | None = None     # which replicate of its run the file is, given by the view
    condition: str = ""                    # the file's generation condition, given by the view
    # Burst by burst: s since the first burst, droplets counted, rate /s, diameter, CV %.
    points: tuple[tuple[float, float, float, float, float], ...] = ()
    camera_fps: float = 0.0          # the camera's rate the bursts were measured with: rate × spacing / speed

    @property
    def file_id(self) -> str:
        return "live"


def live_qc(run_dir: str | Path, video_path: str | Path) -> LiveQC | None:
    """The live QC of one video, from the rows of its run's timeline that carry its recording id."""
    path = Path(run_dir) / rundb.DB_NAME
    stem = Path(video_path).stem
    if not path.is_file():
        return None
    try:
        rows = [row for row in rundb.timeline_rows(path)
                if str(row.get("state") or "") and str(row.get("recording_id") or "") == stem]
    except (OSError, sqlite3.DatabaseError):
        return None
    if not rows:
        return None
    last = rows[-1]
    rates = [value for value in (_num(row.get("rate_hz")) for row in rows) if value]
    diameters = [value for value in (_num(row.get("diameter")) for row in rows) if value]
    counts = [value for value in (_num(row.get("count")) for row in rows) if value is not None]
    times = [_num(row.get("elapsed_s")) for row in rows]
    if any(t is None for t in times):
        times = [float(i) for i in range(len(rows))]                     # no clock: one tick a burst
    points = tuple((round(t - times[0], 3), _num(row.get("count")) or 0.0, _num(row.get("rate_hz")) or 0.0,
                    _num(row.get("diameter")) or 0.0, _num(row.get("cv_percent")) or 0.0)
                   for t, row in zip(times, rows))
    implied = [rate * spacing / speed for rate, spacing, speed in
               ((_num(row.get("rate_hz")), _num(row.get("spacing_px")), _num(row.get("speed_px_frame"))) for row in rows)
               if rate and spacing and speed]
    return LiveQC(
        camera_fps=round(float(median(implied)), 1) if implied else 0.0,
        rate_hz=float(median(rates)) if rates else 0.0, rate_half=_num(last.get("rate_half")) or 0.0,
        diameter=float(median(diameters)) if diameters else 0.0, diameter_half=_num(last.get("diameter_half")) or 0.0,
        diameter_unit=str(last.get("diameter_unit") or "px"),
        cv_percent=_num(last.get("cv_percent")) or 0.0, cv_half=_num(last.get("cv_half")) or 0.0,
        count=max(counts) if counts else 0.0, bursts=len(rows), state=str(last.get("state") or ""),
        run=Path(run_dir).name, source_path=str(video_path), points=points,
    )


def state_html(state: str) -> str:
    """The rig's state of a recording in its colour: STABLE green, UNSTABLE red, SETTLING amber."""
    colour = theme.QC_STATE_COLORS.get(str(state).upper(), theme.PALETTE.text_muted)
    return f'<span class="qc-state" style="color:{colour}">{html.escape(str(state))}</span>'


def live_cells(live: LiveQC, sample_id: str, color: str, *, active: bool = True) -> dict[str, str]:
    """The live QC as a row of the results table, under the analysis of the same video."""
    off = "" if active else " results-off"

    def cell(inner: str) -> str:
        return f'<div class="results-cell results-live{off}">{inner}</div>'

    def pm(value: float, half: float, digits: int) -> str:
        text = f"{value:.{digits}f}" + (f" ± {half:.{digits}f}" if half else "")
        return f'<span class="n">{text}</span>'

    swatch = f'<span class="swatch" style="background:{color}"></span>' if sample_id else "↳ "
    return {
        "sample": cell(f'{swatch}{html.escape(sample_id) if sample_id else "live"}'
                       f'<div class="sub">on the rig, {live.bursts} bursts</div>'),
        "droplets": cell(f'{live.count:,.0f}'.replace(",", " ") + '<div class="sub">counted live</div>'),
        "inclusions": cell("—"),
        "l_over_w": cell("—"),
        "volume": cell("—"),
        "diameter": cell(pm(live.diameter, live.diameter_half, 1) + f'<div class="sub">{html.escape(live.diameter_unit)}</div>'
                         if live.diameter else "—"),
        "area": cell("—"),
        "cv": cell(pm(live.cv_percent, live.cv_half, 1) if live.cv_percent else "—"),
        "rate": cell(pm(live.rate_hz, live.rate_half, 0) if live.rate_hz else "—"),
        "speed": cell("—"),
        "analysed": cell(f'{state_html(live.state)}<div class="sub">while recording</div>'),
    }


SOURCES = ("opencv", "cellpose", "live")                 # what a sample's data can come from
SOURCE_LABELS = {"opencv": "OpenCV", "cellpose": "Cellpose", "live": "Live"}
RESULT_FIELDS = ("sample", "droplets", "inclusions", "l_over_w", "cv", "volume", "diameter", "area", "rate", "speed",
                 "analysed")
RESULT_LABELS = {"sample": "Sample", "condition": "Condition", "droplets": "Droplets", "inclusions": "Inclusions",
                 "l_over_w": "L/w", "volume": "Volume, nL", "diameter": "Projected diameter, µm",
                 "area": "Area, µm²", "cv": "CV, %", "rate": "Rate, /s", "speed": "Speed, mm/s",
                 "analysed": "Analysed"}


def results_cells(result: FileResult, color: str, *, active: bool = True) -> dict[str, str]:
    """One file's row of the results table, each cell as HTML: the number with its distribution."""
    off = "" if active else " results-off"

    def cell(inner: str) -> str:
        return f'<div class="results-cell{off}">{inner}</div>'

    with_inclusions = sum(1 for count in result.inclusion_counts if count)
    summary = settings_summary(result.settings)
    return {
        "sample": cell(f'<span class="swatch" style="background:{color}"></span>{html.escape(result.sample_id)}'
                       f'<div class="sub">{html.escape(result.engine)}</div>'),
        "droplets": cell(f'{result.droplets}<div class="sub">{result.frames} frames</div>'),
        "inclusions": cell(f'{result.inclusions}<div class="sub">in {with_inclusions} droplets</div>'
                           + spark(result.inclusion_counts)) if result.inclusion_counts else cell("—"),
        "l_over_w": cell(_distribution(result.mean_l_over_w, result.std_l_over_w, result.l_over_w, 2)
                         + f'<div class="sub">{size_text(result)}</div>' if result.lengths else "—"),
        "volume": cell(volume_text(result) or "—"),
        "diameter": cell(_distribution(result.mean_diameter, result.std_diameter, result.diameters, 1)),
        "area": cell(_distribution(result.mean_area, result.std_area, result.areas, 0)),
        "cv": cell(f"{result.size_cv_percent:.1f}" if result.size_cv_percent is not None else "—"),
        "rate": cell((_distribution(result.rate_hz, 0.0, [1.0 / p for p in result.periods_s if p > 0], 1)
                      + (f'<div class="sub" title="{html.escape(result.rate_note)}">{html.escape(result.rate_note)}</div>'
                         if result.rate_note else "")
                      + (f'<div class="sub">expected {result.expected_hz:.0f} from {result.dispersed_ul_min:g} µL/min'
                         '</div>' if result.expected_hz else "")) if result.rate_hz else "—"),
        "speed": cell(_distribution(result.speed_mm_s, 0.0, result.speeds_mm_s, 2) if result.speed_mm_s else "—"),
        "analysed": cell(f'{html.escape(result.analyzed_at or "earlier")}'
                         f'<div class="sub" title="{html.escape(summary)}">{html.escape(_short(summary, 48))}</div>'),
    }


def results_table_html(results: list[FileResult]) -> str:
    """The results as one HTML table (what the per-file rows hold, without the Use column)."""
    if not results:
        return ""
    fields = [f for f in RESULT_FIELDS if f != "inclusions" or any(r.inclusion_counts for r in results)]
    head = "".join(f"<th>{html.escape(RESULT_LABELS[f])}</th>" for f in fields)
    body = "".join("<tr>" + "".join(f"<td>{results_cells(r, chart_color(i))[f]}</td>" for f in fields) + "</tr>"
                   for i, r in enumerate(results))
    return f'<table class="results"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


def size_text(result: FileResult) -> str:
    """L and W of the mean droplet over the channel's w, as a cell's second line."""
    return f"L {result.mean_length:.1f} · W {result.mean_width:.1f} · w {result.channel_width_um:g} µm"


def volume_text(result: FileResult) -> str:
    """The plug volume per droplet, with the flow's when the recording has its flows; empty without either."""
    parts = [f'<span class="n">{result.volume_nl:.3f}</span>'] if result.volume_nl else []
    if result.flow_volume_nl:
        parts.append(f'<div class="sub">flow {result.flow_volume_nl:.3f}</div>')
    return "".join(parts)


def _distribution(value: float, sd: float, samples, digits: int) -> str:
    if not value and not samples:
        return "—"
    text = f"{value:.{digits}f} ± {sd:.{digits}f}" if sd else f"{value:.{digits}f}"
    return f'<span class="n">{text}</span>{spark(samples)}'


# -- plots -----------------------------------------------------------------------------

def chart_color(index: int) -> str:
    return theme.CHART_COLORS[index % len(theme.CHART_COLORS)]


def short_names(names: list[str], *, keep: int = 12) -> dict[str, str]:
    """Each name without the start they all share, so plots say what differs between the samples.

    Recordings are named run_<id>_step01_<stamp>: with the run id gone, step01 and its stamp remain.
    """
    distinct = list(dict.fromkeys(names))
    if len(distinct) < 2:
        return {name: name for name in names}
    prefix = 0
    while all(len(name) > prefix and name[prefix] == distinct[0][prefix] for name in distinct):
        prefix += 1
    shared = distinct[0][:prefix]
    prefix = min(len(shared), min(len(name) for name in distinct) - keep)
    prefix = max(shared[:prefix].rfind(sep) + 1 for sep in "_ -")    # cut at a word, not mid-way through one
    if prefix < 4:
        return {name: name for name in names}
    return {name: name[prefix:] for name in names}


def _name_key(result: Any) -> tuple[str, str, str, str]:
    return (result.run, result.source_path, result.sample_id, result.file_id)


def _file_key(item: Any) -> tuple[str, str]:
    """The file an analysed result or a live line is of: the two share one style."""
    return (item.run, item.source_path)


def _names(results: list[Any]) -> dict[tuple[str, str, str, str], str]:
    """A name per plotted series, analysed or live: the sample's, shortened to what differs, "live" added
    for the rig's line, and told apart by the run's time and then a number when two files share one."""
    short = short_names([result.sample_id for result in results])
    names: dict[tuple[str, str, str, str], str] = {}
    taken: dict[str, int] = {}
    for result in results:
        name = short[result.sample_id] + (" live" if isinstance(result, LiveQC) else "")
        if name in taken.values() or name in taken:
            stamp = result.run[:15]
            if len(stamp) == 15 and stamp[8] == "_" and stamp[9:11].isdigit() and f"{stamp[9:11]}:{stamp[11:13]}" not in name:
                name = f"{name} {stamp[9:11]}:{stamp[11:13]}"
        base, n = name, 2
        while name in taken:
            name, n = f"{base} #{n}", n + 1
        taken[name] = 1
        names[_name_key(result)] = name
    return names


def plot_styles(items: Sequence[Any], listed: Sequence[str] | None = None) -> dict[tuple[str, str], SeriesStyle]:
    """A style per file among the items: its group's hue and its replicate's shade (see series_style).

    A file's group is its set when it has one, else what its sample name says: two files given one
    sample name are replicates of it. LISTED is every file's set or sample name on the screen, in
    order, so a group keeps its hue whichever files are ticked.
    """
    labels: dict[tuple[str, str], str] = {}
    groups: dict[str, str] = {}
    seen: dict[str, int] = {}
    for item in items:
        key = _file_key(item)
        if key in labels:
            continue
        n = seen.get(item.sample_id, 0) + 1
        seen[item.sample_id] = n
        labels[key] = item.sample_id if n == 1 else f"{item.sample_id} #{n}"
        if getattr(item, "condition", ""):
            groups[labels[key]] = item.condition
    styles = series_styles(list(labels.values()), listed=list(listed or []), groups=groups)
    return {key: styles[label] for key, label in labels.items()}


def histogram_edges(values: list[float], *, max_bins: int = 40, min_bins: int = 8) -> list[float]:
    """Bin edges by the Freedman-Diaconis rule, between a sensible minimum and maximum of bins."""
    array = np.asarray(values, dtype=float)
    low, high = float(array.min()), float(array.max())
    if high <= low:
        low, high = low - 0.5, high + 0.5
    q1, q3 = np.percentile(array, (25, 75))
    width = 2 * (q3 - q1) * len(array) ** (-1 / 3)
    bins = int(math.ceil((high - low) / width)) if width > 0 else max_bins
    bins = max(min_bins, min(max_bins, bins))
    return [low + (high - low) * i / bins for i in range(bins + 1)]


def bin_labels(edges: list[float]) -> list[str]:
    """Bin centres written to the precision the bin width needs, so neighbours read differently."""
    width = edges[1] - edges[0] if len(edges) > 1 else 1.0
    digits = max(0, -math.floor(math.log10(width))) if width > 0 else 0
    return [f"{(a + b) / 2:.{digits}f}" for a, b in zip(edges, edges[1:])]


def _plotted(results: Sequence[FileResult], lives: Sequence[LiveQC] = (),
             listed: Sequence[str] | None = None) -> list[tuple[Any, SeriesStyle, str]]:
    """Every series to draw with its style and its name: the analysed files first, then the live lines."""
    items: list[Any] = [*results, *lives]
    names, styles = _names(items), plot_styles(items, listed)
    return [(item, styles[_file_key(item)], names[_name_key(item)]) for item in items]


def l_over_w_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                   listed: Sequence[str] | None = None) -> dict[str, Any]:
    """The videos' droplet sizes: L/w, each droplet's length along the channel over the channel's width."""
    return histogram_chart("L/w distribution", [r for r in results if r.engine != "cellpose"],
                           lambda r: r.l_over_w, listed=listed)


def diameter_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                   listed: Sequence[str] | None = None) -> dict[str, Any]:
    """The image folders' droplet diameters; a video's size is L/w (see l_over_w_chart)."""
    return histogram_chart("Diameter distribution (µm)", [r for r in results if r.engine == "cellpose"],
                           lambda r: r.diameters, listed=listed)


def histogram_chart(title: str, results: list[FileResult], values_of: Callable[[FileResult], Sequence[float]], *,
                    listed: Sequence[str] | None = None) -> dict[str, Any]:
    plotted = [(item, style, name) for item, style, name in _plotted(results, (), listed) if values_of(item)]
    values = [value for item, _style, _name in plotted for value in values_of(item)]
    if not values:
        return _empty_chart(title)
    edges = histogram_edges(values)
    labels = bin_labels(edges)
    width = edges[1] - edges[0]
    series = []
    for item, style, name in plotted:
        counts = [0] * len(labels)
        for value in values_of(item):
            counts[min(len(labels) - 1, int((value - edges[0]) / width))] += 1
        series.append({"name": name, "type": "bar", "data": counts, "barMaxWidth": 18,
                       "itemStyle": {**style.item(), "opacity": 0.82}, "emphasis": {"focus": "series"}})
    return {
        "title": _title(title),
        "animation": False,
        "tooltip": {"trigger": "axis"},
        "legend": _legend(),
        "grid": _grid(bottom=58),
        "xAxis": {"type": "category", "data": labels,
                  "axisLabel": {"rotate": 45, "fontSize": 10, "hideOverlap": True}},
        "yAxis": _value_axis("droplets"),
        "series": series,
    }


def timeline_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                   listed: Sequence[str] | None = None) -> dict[str, Any]:
    """Droplets counted against time since each file's first frame: the slope is the rate.

    Files start at different frames of different recordings, so each is laid from its own
    start; a steady train is a straight line, a change of rate a bend, a stop a plateau.
    The rig's live count runs over the whole recording, thinner, from its first burst.
    """
    series = []
    for item, style, name in _plotted(results, lives, listed):
        if isinstance(item, LiveQC):
            points = [[t, count] for t, count, _rate, _d, _cv in item.points]
        else:
            points = [[round(t, 4), n] for n, t in enumerate(item.arrivals_s, start=1)]
        if not points:
            continue
        if len(points) > 4000:
            step = len(points) // 4000 + 1
            points = points[::step] + [points[-1]]
        series.append(_line(name, points, style, live=isinstance(item, LiveQC)))
    return _time_chart("Droplets over time", "droplets", series)


def l_over_w_time_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                        listed: Sequence[str] | None = None) -> dict[str, Any]:
    """L/w as the recording went on: the analysis's median per second of video."""
    series = []
    for item, style, name in _plotted([r for r in results if r.channel_width_um], (), listed):
        points = _per_second([(t, length / item.channel_width_um) for t, length in item.timed_lengths])
        if points:
            series.append(_line(name, points, style))
    return _time_chart("L/w over time", "L/w", series)


def diameter_time_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                        listed: Sequence[str] | None = None) -> dict[str, Any]:
    """The projected diameter as the recording went on: the analysis's median per second of video, the
    rig's per burst (thinner); a live line in px, from a rig without a scale, is left out."""
    series = []
    for item, style, name in _plotted(results, lives, listed):
        if isinstance(item, LiveQC):
            points = [[t, d] for t, _count, _rate, d, _cv in item.points if d] if item.diameter_unit == "um" else []
        else:
            points = _per_second(item.timed_diameters)
        if points:
            series.append(_line(name, points, style, live=isinstance(item, LiveQC)))
    return _time_chart("Projected diameter over time (µm)", "µm", series)


def rate_time_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                    listed: Sequence[str] | None = None) -> dict[str, Any]:
    """The generation rate as the recording went on: droplets the analysis saw arrive per second of
    video, and the rate the rig measured at each burst (thinner)."""
    series = []
    for item, style, name in _plotted(results, lives, listed):
        if isinstance(item, LiveQC):
            points = [[t, rate] for t, _count, rate, _d, _cv in item.points if rate]
        else:
            points = _per_second([(t, 1.0) for t in item.arrivals_s], reduce=len) if len(item.arrivals_s) > 1 else []
        if points:
            series.append(_line(name, points, style, live=isinstance(item, LiveQC)))
    return _time_chart("Rate over time (/s)", "/s", series)


def _line(name: str, points: list, style: SeriesStyle, *, live: bool = False) -> dict[str, Any]:
    return {"name": name, "type": "line", "showSymbol": style.marked, "symbol": style.symbol, "symbolSize": 6,
            "silent": True, "data": points, "lineStyle": style.line(live=live),
            "itemStyle": {"color": style.color, **({"opacity": 0.8} if live else {})}}


def _per_second(points: Sequence[tuple[float, float]], *, reduce: Callable = median) -> list[list[float]]:
    """Points (s, value) folded into one a second: the median of the second (or its count), at its middle."""
    seconds: dict[int, list[float]] = {}
    for t, value in points:
        seconds.setdefault(int(t), []).append(value)
    return [[second + 0.5, round(float(reduce(values)), 3)] for second, values in sorted(seconds.items())]


def _time_chart(title: str, unit: str, series: list[dict[str, Any]], *,
                xname: str = "s since the first frame") -> dict[str, Any]:
    return {
        "title": _title(title),
        "animation": False,
        "tooltip": {"trigger": "axis"},
        "legend": _legend(),
        "grid": _grid(right=28),
        "xAxis": _value_axis(xname),
        "yAxis": _value_axis(unit),
        "series": series,
    }


def positions_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                    listed: Sequence[str] | None = None) -> dict[str, Any]:
    return scatter_chart("Droplet positions (px)", "x", "y", results, lambda d: [d[1], d[2]], invert_y=True,
                         listed=listed)


def area_x_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                 listed: Sequence[str] | None = None) -> dict[str, Any]:
    return scatter_chart("Area along x (µm²)", "x px", "µm²", results, lambda d: [d[1], d[3]] if d[3] else None,
                         listed=listed)


def scatter_chart(title: str, xname: str, yname: str, results: list[FileResult],
                  project: Callable[[tuple[float, float, float, float]], list[float] | None],
                  *, invert_y: bool = False, listed: Sequence[str] | None = None) -> dict[str, Any]:
    series = []
    for item, style, name in _plotted(results[:8], (), listed):
        data = [point for point in (project(detection) for detection in item.detections) if point is not None]
        if data:
            series.append({"name": name, "type": "scatter", "symbol": style.symbol, "symbolSize": 4, "data": data,
                           "itemStyle": {"color": style.color}})
    return {
        "title": _title(title),
        "animation": False,
        "tooltip": {},
        "legend": _legend(),
        "grid": _grid(),
        "xAxis": _value_axis(xname),
        "yAxis": _value_axis(yname, inverse=invert_y),
        "series": series,
    }


def per_sample_chart(title: str, unit: str, results: Sequence[FileResult], lives: Sequence[LiveQC],
                     analysed: Callable[[FileResult], float | None], measured: Callable[[LiveQC], float | None],
                     *, listed: Sequence[str] | None = None, digits: int = 1) -> dict[str, Any]:
    """One place per ticked sample, a bar per source side by side: the video's analysis, the image
    folder's analysis a shade lighter, and, hatched, what the rig measured live. A sample with only
    some of them shows those; samples stand in the list's order, so replicates sit next to each other."""
    items = [*results, *lives]
    short = short_names([item.sample_id for item in items])
    styles = plot_styles(items, listed)
    samples: dict[str, dict[str, Any]] = {}
    for item in items:
        entry = samples.setdefault(item.sample_id, {"name": short[item.sample_id], "style": None,
                                                    "opencv": None, "cellpose": None, "live": None})
        style = styles[_file_key(item)]
        if isinstance(item, LiveQC):
            entry["live"] = measured(item)
        elif item.engine == "cellpose":
            entry["cellpose"] = analysed(item)
        else:
            entry["opencv"] = analysed(item)
        if entry["style"] is None or (not isinstance(item, LiveQC) and item.engine != "cellpose"):
            entry["style"] = style                      # the video's style names the sample's colour
    shown = [entry for entry in samples.values() if any(entry[kind] is not None for kind in SOURCES)]
    if not shown:
        return _empty_chart(title)

    def bars(kind: str) -> dict[str, Any]:
        def item_style(entry: dict[str, Any]) -> dict[str, Any]:
            style = entry["style"].item(live=kind == "live")
            return {**style, "opacity": 0.65} if kind == "cellpose" else style
        return {"name": SOURCE_LABELS[kind], "type": "bar", "barMaxWidth": 28, "barGap": "10%",
                "data": [{"value": round(entry[kind], digits) if entry[kind] is not None else None,
                          "itemStyle": item_style(entry)} for entry in shown],
                "label": {"show": True, "position": "top", "fontSize": 9, "formatter": "{c}"}}

    series = [bars(kind) for kind in SOURCES if any(entry[kind] is not None for entry in shown)]
    return {
        "title": _title(title),
        "animation": False,
        "tooltip": {"trigger": "axis"},
        "legend": _legend() if len(series) > 1 else {"show": False},
        "grid": _grid(bottom=48),
        "xAxis": {"type": "category", "data": [entry["name"] for entry in shown],
                  "axisLabel": {"rotate": 25, "fontSize": 10, "hideOverlap": True, "width": 90,
                                "overflow": "truncate"}},
        "yAxis": _value_axis(unit),
        "series": series,
    }


def l_over_w_per_sample_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                              listed: Sequence[str] | None = None) -> dict[str, Any]:
    """One place per sample: its videos' mean L/w; the rig's live QC and image folders have none."""
    return per_sample_chart("L/w per sample", "L/w", results, (),
                            lambda r: r.mean_l_over_w if r.lengths else None, lambda live: None,
                            listed=listed, digits=2)


def diameter_per_sample_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                              listed: Sequence[str] | None = None) -> dict[str, Any]:
    """One place per sample: the projected diameter of its video's droplets, its image folder's diameter
    and the rig's."""
    return per_sample_chart("Projected diameter per sample (µm)", "µm", results, lives,
                            lambda r: r.mean_diameter if r.diameters else None,
                            lambda live: live.diameter if live.diameter and live.diameter_unit == "um" else None,
                            listed=listed)


def cv_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
             listed: Sequence[str] | None = None) -> dict[str, Any]:
    """One place per sample: the spread of its droplet sizes as CV in percent, of L for a video and of
    the diameter for an image folder, and the CV the rig had over the whole recording."""
    return per_sample_chart("CV of size per sample (%)", "CV %", results, lives,
                            lambda r: r.size_cv_percent, lambda live: live.cv_percent or None,
                            listed=listed, digits=2)


def rate_per_sample_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                          listed: Sequence[str] | None = None) -> dict[str, Any]:
    return per_sample_chart("Rate per sample (/s)", "/s", results, lives, lambda r: r.rate_hz or None,
                            lambda live: live.rate_hz or None, listed=listed, digits=0)


def inclusions_chart(results: list[FileResult], lives: Sequence[LiveQC] = (), *,
                     listed: Sequence[str] | None = None) -> dict[str, Any]:
    """How many droplets of each sample hold 0, 1, 2 ... inclusions; empty for samples without any."""
    keys = sorted({count for result in results for count in result.inclusion_counts})
    series = []
    for item, style, name in _plotted(results, (), listed):
        if not item.inclusion_counts:
            continue
        counts = {key: 0 for key in keys}
        for value in item.inclusion_counts:
            counts[value] += 1
        series.append({"name": name, "type": "bar", "barMaxWidth": 24,
                       "data": [counts[key] for key in keys], "itemStyle": style.item()})
    return {
        "title": _title("Inclusions per droplet"),
        "animation": False,
        "tooltip": {"trigger": "axis"},
        "legend": _legend(),
        "grid": _grid(bottom=44),
        "xAxis": {"type": "category", "data": [str(key) for key in keys], "name": "inclusions",
                  "nameLocation": "middle", "nameGap": 22, "axisLabel": {"fontSize": 10}},
        "yAxis": _value_axis("droplets"),
        "series": series,
    }


def has_inclusions(results: list[FileResult]) -> bool:
    return any(result.inclusion_counts for result in results)


def size_histogram_chart(sizes: Sequence[float], window: tuple[float | None, float | None] | None, *,
                         unit: str = "µm") -> dict[str, Any]:
    """Every object's size as a histogram, the kept window shaded: what the size filter keeps and leaves."""
    values = [float(v) for v in sizes if v and math.isfinite(v)]
    title = f"Sizes of every object ({unit})"
    if not values:
        return _empty_chart(title)
    edges = histogram_edges(values)
    labels = bin_labels(edges)
    width = edges[1] - edges[0]
    counts = [0] * len(labels)
    for value in values:
        counts[min(len(labels) - 1, int((value - edges[0]) / width))] += 1
    low, high = window or (None, None)
    inside = [i for i, (a, b) in enumerate(zip(edges, edges[1:]))
              if (low is None or b > low) and (high is None or a < high)]
    series: dict[str, Any] = {"name": "objects", "type": "bar", "data": counts, "barMaxWidth": 18,
                              "itemStyle": {"color": theme.PALETTE.text_muted, "opacity": 0.8}}
    if inside and (low is not None or high is not None):
        series["markArea"] = {"silent": True, "itemStyle": {"color": theme.PALETTE.success, "opacity": 0.18},
                              "data": [[{"xAxis": labels[inside[0]], "name": "kept"}, {"xAxis": labels[inside[-1]]}]]}
    return {
        "title": _title(title),
        "animation": False,
        "tooltip": {"trigger": "axis"},
        "grid": _grid(bottom=48),
        "xAxis": {"type": "category", "data": labels,
                  "axisLabel": {"rotate": 45, "fontSize": 10, "hideOverlap": True}},
        "yAxis": _value_axis("objects"),
        "series": [series],
    }


RESULT_SECTIONS = (("aggregated", "Aggregated"), ("opencv", "OpenCV"), ("cellpose", "Cellpose"),
                   ("live", "Live QC + Fluidics"))
_CHARTS = {
    "l_over_w_distribution": l_over_w_chart, "diameter_distribution": diameter_chart, "cv_per_sample": cv_chart,
    "droplet_timeline": timeline_chart, "l_over_w_over_time": l_over_w_time_chart,
    "diameter_over_time": diameter_time_chart, "rate_over_time": rate_time_chart,
    "droplet_positions": positions_chart, "area_along_x": area_x_chart,
    "inclusions_per_droplet": inclusions_chart, "l_over_w_per_sample": l_over_w_per_sample_chart,
    "diameter_per_sample": diameter_per_sample_chart, "rate_per_sample": rate_per_sample_chart,
}
_VIEW_CHARTS = {
    "all": ("l_over_w_distribution", "diameter_distribution", "cv_per_sample", "droplet_timeline",
            "l_over_w_over_time", "diameter_over_time", "rate_over_time", "droplet_positions", "area_along_x",
            "inclusions_per_droplet"),
    "aggregated": ("l_over_w_per_sample", "diameter_per_sample", "cv_per_sample", "rate_per_sample"),
    "opencv": ("l_over_w_distribution", "droplet_timeline", "l_over_w_over_time", "diameter_over_time",
               "rate_over_time", "droplet_positions", "area_along_x"),
    "cellpose": ("diameter_distribution", "inclusions_per_droplet"),
}


def result_charts(results: list[FileResult], lives: Sequence[LiveQC] = (), *, view: str = "all",
                  listed: Sequence[str] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The plots of a Results section, named for export: only those the ticked files have data for.

    aggregated sets every file side by side, one number each, the rig's live number beside the
    analysis's; opencv has the video analyses' distributions and time series; cellpose the image
    folders' diameters and inclusions. The live section is per run: see runs_charts. A plot with
    nothing to show is not shown.
    """
    if view == "opencv":
        results, lives = [r for r in results if r.engine == "opencv"], ()
    elif view == "cellpose":
        results, lives = [r for r in results if r.engine == "cellpose"], ()
    charts = []
    for name in _VIEW_CHARTS.get(view, _VIEW_CHARTS["all"]):
        chart = _CHARTS[name](results, lives, listed=listed)
        if any(series.get("data") for series in chart.get("series", ())):
            charts.append((name, chart))
    return charts


CHANNEL_DASHES: tuple[Any, ...] = ("solid", "dashed", [12, 4, 3, 4])     # Oil L, Cells M, Beads M, as on the rig's plots


@dataclass(frozen=True)
class RunPlot:
    """One run to draw on the live plots: its folder, its name, and its ticked recordings by id, each
    with its sample's name and style."""
    run_dir: str
    label: str = ""
    files: dict[str, tuple[str, SeriesStyle]] = field(default_factory=dict)


def run_label(run_dir: str | Path) -> str:
    """A run folder's name as the screen says it: the name with the run's time, "K7Q-03 16:43"."""
    name = Path(run_dir).name
    stamp, _sep, rest = name.partition("_")
    if len(name) > 15 and name[8] == "_" and name[:8].isdigit() and name[9:15].isdigit():
        return f"{name[16:]} {name[9:11]}:{name[11:13]}"
    return name


def run_charts(run_dir: str | Path, files: dict[str, tuple[str, SeriesStyle]] | None = None, *,
               label: str = "") -> list[tuple[str, dict[str, Any]]]:
    return runs_charts([RunPlot(str(run_dir), label or run_label(run_dir), dict(files or {}))])


def runs_charts(runs: Sequence[RunPlot]) -> list[tuple[str, dict[str, Any]]]:
    """The ticked recordings' steps, stacked, as the rig's Review stage shows them: every step from its
    own start, so steps and runs overlay; pressure and flow per channel, then the droplet rate and CV.

    A recording is drawn in its sample's colour, a channel in its line pattern. Its step is the one
    its bursts fall in; a recording outside any step (a run without events) is its bursts' span.
    """
    from admet.core.runs import sealed_record
    from admet.core.timeline import QC_LIMIT_PERCENT, read_fluidics, read_qc, step_segments

    xname = "s since the step began"
    readings: dict[str, list[dict[str, Any]]] = {"pressure": [], "flow": []}
    rate_series: list[dict[str, Any]] = []
    cv_series: list[dict[str, Any]] = []
    for run in runs:
        path = Path(run.run_dir) / rundb.DB_NAME
        if not path.is_file():
            continue
        try:
            t, pressures, flows = read_fluidics(path)
            qc = read_qc(path)
        except (OSError, ValueError):
            continue
        if qc is None:
            continue                                          # no recording, nothing a ticked file is of
        record = sealed_record(run.run_dir)
        polling = record.get("artifacts", {}).get("polling_origin_monotonic")
        events = [e for e in record.get("events", []) if isinstance(e, dict)] if type(polling) in (int, float) else []
        segments = step_segments(events, polling or 0.0) if events else []
        for chunk in qc.chunks(np.ones(len(qc.t), dtype=bool)):
            recording = qc.recording[chunk[0]]
            if recording not in run.files:
                continue                                      # not ticked
            name, style = run.files[recording]
            style = style or series_styles([name])[name]
            first, last = float(qc.t[chunk[0]]), float(qc.t[chunk[-1]])
            step = next(((s, e) for _n, s, e in segments if s <= last and first <= e), None)
            start, end = step if step else (first, last)
            inside = (t >= start) & (t <= end)
            for key, values_by_channel in (("pressure", pressures), ("flow", flows)):
                for channel, values in enumerate(values_by_channel):
                    points = _thin([[round(float(a) - start, 3), round(float(b), 3)]
                                    for a, b in zip(t[inside], values[inside]) if math.isfinite(b)], 2000)
                    if not points:
                        continue
                    label = FLUIDIC_CHANNEL_LABELS[channel] if channel < len(FLUIDIC_CHANNEL_LABELS) else f"channel {channel}"
                    readings[key].append({"name": f"{name} · {label}", "type": "line", "showSymbol": False,
                                          "silent": True, "data": points,
                                          "lineStyle": {"color": style.color, "width": 1.5,
                                                        "type": CHANNEL_DASHES[channel % len(CHANNEL_DASHES)]},
                                          "itemStyle": {"color": style.color}})
            times = [round(float(value) - start, 3) for value in qc.t[chunk]]
            rate = [[at, round(float(v), 1)] for at, v in zip(times, qc.rate[chunk]) if math.isfinite(v) and v > 0]
            cv = [[at, round(float(v), 2)] for at, v in zip(times, qc.cv[chunk]) if math.isfinite(v) and v > 0]
            if rate:
                rate_series.append(_line(name, rate, style))
            if cv:
                cv_series.append(_line(name, cv, style))
    if cv_series:
        cv_series[0]["markLine"] = {"silent": True, "symbol": "none",
                                    "lineStyle": {"color": theme.PALETTE.danger_hover, "type": "dashed", "width": 1},
                                    "label": {"formatter": f"{QC_LIMIT_PERCENT:g} %", "fontSize": 9},
                                    "data": [{"yAxis": QC_LIMIT_PERCENT}]}
    charts = [("pressure", _time_chart("Pressure (mbar)", "mbar", readings["pressure"], xname=xname)),
              ("flow", _time_chart("Flow (µL/min)", "µL/min", readings["flow"], xname=xname)),
              ("droplets", _time_chart("Droplets (/s)", "/s", rate_series, xname=xname)),
              ("droplet_cv", _time_chart("Droplet CV (%)", "%", cv_series, xname=xname))]
    ends = [point[0] for _name, chart in charts for series in chart["series"] for point in series["data"]]
    for _name, chart in charts:                                   # the four on one clock, as linked plots
        chart["xAxis"].update({"min": 0, "max": math.ceil(max(ends)) if ends else 1})
    return [(name, chart) for name, chart in charts if any(s.get("data") for s in chart["series"])]


def _thin(points: list, limit: int) -> list:
    if len(points) <= limit:
        return points
    step = len(points) // limit + 1
    return points[::step] + [points[-1]]


AGGREGATED_FIELDS = ("sample", "condition", "droplets", "l_over_w", "cv", "rate", "analysed")


SAMPLE_FIELDS = ("sample", "opencv", "cv_droplets", "cv_l_over_w", "cv_cv", "cv_volume", "cv_diameter", "cv_rate",
                 "cv_excluded", "cellpose", "cp_diameter", "cp_cv", "cp_inclusions", "cp_excluded", "live", "live_rate",
                 "live_cv")
SAMPLE_LABELS = {"sample": "Sample", "opencv": "OpenCV", "cv_droplets": "Droplets", "cv_l_over_w": "L/w",
                 "cv_cv": "CV of L, %", "cv_volume": "Volume, nL", "cv_diameter": "Projected d, µm",
                 "cv_rate": "Rate, /s", "cv_excluded": "Excluded", "cellpose": "Cellpose", "cp_diameter": "d, µm",
                 "cp_cv": "CV, %", "cp_inclusions": "Incl.", "cp_excluded": "Excluded", "live": "Live",
                 "live_rate": "Rate, /s", "live_cv": "CV, %"}
SAMPLE_TICKS = ("opencv", "cellpose", "live")
SAMPLE_HTML = tuple(field for field in SAMPLE_FIELDS if field not in SAMPLE_TICKS)


def sample_cells(name: str, style: SeriesStyle | None, opencv: FileResult | None, cellpose: FileResult | None,
                 live: LiveQC | None, ticks: dict[str, bool], *, status: dict[str, str] | None = None) -> dict[str, Any]:
    """One sample's line of the Results table: a tick per source it has, OpenCV, Cellpose and Live, and the
    numbers of each beside its tick, greyed when the tick is off: the kept objects' median size with the
    mean under it, the CV of the size, and what the filters excluded. STATUS says, per source, why a
    number is missing: "stale", "not run"."""
    colour = style.color if style is not None else "var(--text-disabled)"
    status = status or {}

    def cell(main: str, *, on: bool = True, sub: str = "") -> str:
        off = "" if on else " results-off"
        inner = f'<span class="n">{main}</span>' + (f'<div class="sub">{sub}</div>' if sub else "")
        return f'<div class="results-cell{off}">{inner}</div>'

    sized = opencv is not None and bool(opencv.lengths)

    def missing(kind: str) -> str:
        return html.escape(status.get(kind, "—"))

    def excluded(result: FileResult | None) -> str:
        if result is None:
            return "—"
        if not result.filter_report:
            return "not filtered yet"
        report = result.filter_report
        head = f"{report.get('excluded', 0)} of {report.get('objects', 0)} · {report.get('excluded_volume_pct', 0):g} % of the volume"
        return head + (f'<div class="sub" title="{html.escape(result.excluded_text)}">{html.escape(result.excluded_text)}</div>'
                       if result.excluded_text else "")

    on = {kind: bool(ticks.get(kind)) for kind in SAMPLE_TICKS}
    has = {"opencv": opencv is not None, "cellpose": cellpose is not None, "live": live is not None}
    cells: dict[str, Any] = {
        "sample": cell(f'<span class="swatch" style="background:{colour}"></span>{html.escape(name)}'),
        "cv_droplets": cell(f"{opencv.droplets}" if opencv is not None else missing("opencv"), on=on["opencv"]),
        "cv_l_over_w": cell(f"{opencv.median_l_over_w:.2f}" if sized else "—", on=on["opencv"],
                            sub=f"mean {opencv.mean_l_over_w:.2f} · {size_text(opencv)}" if sized else ""),
        "cv_cv": cell(f"{opencv.cv_length_percent:.1f}" if sized else "—", on=on["opencv"]),
        "cv_volume": cell(f"{opencv.volume_nl:.3f}" if sized else "—", on=on["opencv"],
                          sub=f"flow {opencv.flow_volume_nl:.3f}" if sized and opencv.flow_volume_nl else ""),
        "cv_diameter": cell(f"{opencv.mean_diameter:.1f}" if opencv is not None and opencv.diameters else "—", on=on["opencv"]),
        "cv_rate": cell(f"{opencv.rate_hz:.0f}" if opencv is not None and opencv.rate_hz else "—", on=on["opencv"]),
        "cv_excluded": cell(excluded(opencv), on=on["opencv"]),
        "cp_diameter": cell(f"{cellpose.median_diameter:.1f}" if cellpose is not None and cellpose.diameters
                            else missing("cellpose"), on=on["cellpose"],
                            sub=f"mean {cellpose.mean_diameter:.1f}" if cellpose is not None and cellpose.diameters else ""),
        "cp_cv": cell(f"{cellpose.cv_percent:.1f}" if cellpose is not None and cellpose.diameters else "—", on=on["cellpose"]),
        "cp_inclusions": cell(f"{mean(cellpose.inclusion_counts):.2f}" if cellpose is not None and cellpose.inclusion_counts
                              else "—", on=on["cellpose"]),
        "cp_excluded": cell(excluded(cellpose), on=on["cellpose"]),
        "live_rate": cell(f"{live.rate_hz:.0f}" if live is not None and live.rate_hz else "—", on=on["live"],
                          sub=state_html(live.state) if live is not None else ""),
        "live_cv": cell(f"{live.cv_percent:.1f}" if live is not None and live.cv_percent else "—", on=on["live"]),
    }
    for kind in SAMPLE_TICKS:
        cells[kind] = on[kind] and has[kind]
        cells[f"{kind}_has"] = has[kind]
    return cells


def _title(text: str) -> dict[str, Any]:
    return {"text": text, "left": 8, "top": 4, "textStyle": {"fontSize": 13}}


def _legend() -> dict[str, Any]:
    """Under the plot, scrolling, each name cut to fit: a sample name can be a whole file name."""
    return {"bottom": 0, "left": 8, "right": 8, "type": "scroll", "itemWidth": 12, "itemHeight": 8,
            "textStyle": {"fontSize": 9, "width": 120, "overflow": "truncate"}}


def _grid(*, left: int = 58, right: int = 18, top: int = 36, bottom: int = 60) -> dict[str, Any]:
    return {"left": left, "right": right, "top": top, "bottom": bottom, "containLabel": True}


def _value_axis(name: str, *, inverse: bool = False) -> dict[str, Any]:
    axis: dict[str, Any] = {"type": "value", "name": name, "nameLocation": "middle",
                            "nameGap": 34 if name else 22, "axisLabel": {"fontSize": 10, "hideOverlap": True}}
    if inverse:
        axis["inverse"] = True
    return axis


def _empty_chart(title: str) -> dict[str, Any]:
    return {"title": _title(title), "grid": _grid(), "xAxis": {"type": "category", "data": []},
            "yAxis": _value_axis(""), "series": []}


# -- export ----------------------------------------------------------------------------

def export_files(results: list[FileResult], lives: Sequence[LiveQC] = (),
                 details: dict[str, Any] | None = None) -> dict[str, bytes]:
    """The export: droplet.csv, one row per droplet for downstream work; summary.csv, the statistics of
    every exported file and live recording; details.json, everything about the files, the samples and
    how they were analysed. RESULTS and LIVES are the ticked ones, read with the settings of the day."""
    return {"droplet.csv": droplet_csv(results), "summary.csv": summary_csv(results, lives),
            "details.json": json.dumps(details or {}, indent=2, ensure_ascii=False, default=str).encode("utf-8")}


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def droplet_csv(results: list[FileResult]) -> bytes:
    """One row per droplet: who it belongs to, then what it is. The live QC measures bursts, not droplets,
    so its numbers are in summary.csv only. Inclusions are a column only when an exported image folder
    shows them."""
    with_inclusions = any(r.engine == "cellpose" and any(row[6] is not None for row in r.droplet_rows) for r in results)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["sample", "condition", "replicate", "source", "droplet_id", "frame", "l_over_w", "length_um",
                     "width_um", "channel_width_um", "volume_nl", "projected_diameter_um", "droplet_area_um2",
                     "pos_x_um", "pos_y_um", *(["inclusions"] if with_inclusions else [])])
    for result in results:
        for droplet_id, frame, diameter, area, x, y, inclusions, length, width, l_over_w, volume in result.droplet_rows:
            writer.writerow([result.sample_id, result.condition, result.replicate or "", result.engine, droplet_id,
                             "" if frame is None else frame, _blank(l_over_w), _blank(length), _blank(width),
                             _fmt(result.channel_width_um, 1) if length is not None else "", _blank(volume),
                             _blank(diameter), _blank(area), _blank(x), _blank(y),
                             *([_blank(inclusions)] if with_inclusions else [])])
    return out.getvalue().encode("utf-8")


def summary_csv(results: list[FileResult], lives: Sequence[LiveQC] = ()) -> bytes:
    """One row per exported source of a sample: the video's analysis, the image folder's, the rig's live QC."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["sample", "condition", "replicate", "source", "droplets", "l_over_w_mean", "l_over_w_sd",
                     "length_mean_um", "length_sd_um", "length_cv_percent", "width_mean_um", "channel_width_um",
                     "volume_nl", "flow_volume_nl", "projected_diameter_mean_um", "projected_diameter_sd_um",
                     "projected_diameter_cv_percent", "area_mean_um2", "area_sd_um2", "rate_hz", "speed_mm_s",
                     "inclusions_mean", "state", "l_over_w_median", "projected_diameter_median_um", "size_min_um",
                     "size_max_um", "excluded_count", "excluded_volume_percent", "excluded"])
    for r in results:
        imaging = r.engine == "cellpose"
        sized = bool(r.lengths)
        report = r.filter_report or {}
        window = report.get("size_window") or [None, None]
        writer.writerow([r.sample_id, r.condition, r.replicate or "", r.engine, r.droplets,
                         _fmt(r.mean_l_over_w, 4) if sized else "", _fmt(r.std_l_over_w, 4) if sized else "",
                         _fmt(r.mean_length, 3) if sized else "", _fmt(r.std_length, 3) if sized else "",
                         _fmt(r.cv_length_percent, 3) if sized else "", _fmt(r.mean_width, 3) if sized else "",
                         _fmt(r.channel_width_um, 1) if sized else "", _fmt(r.volume_nl, 5) if sized else "",
                         _fmt(r.flow_volume_nl, 5) if r.flow_volume_nl else "",
                         _fmt(r.mean_diameter, 3) if r.diameters else "", _fmt(r.std_diameter, 3) if r.diameters else "",
                         _fmt(r.cv_percent, 3) if r.diameters else "", _fmt(r.mean_area, 2) if r.areas else "",
                         _fmt(r.std_area, 2) if r.areas else "",
                         "" if imaging or not r.rate_hz else _fmt(r.rate_hz, 3),
                         "" if imaging or not r.speed_mm_s else _fmt(r.speed_mm_s, 3),
                         _fmt(mean(r.inclusion_counts), 3) if imaging and r.inclusion_counts else "", "",
                         _fmt(r.median_l_over_w, 4) if sized else "", _fmt(r.median_diameter, 3) if r.diameters else "",
                         _fmt(window[0], 2) if window[0] is not None else "", _fmt(window[1], 2) if window[1] is not None else "",
                         report.get("excluded", "") if report else "",
                         _fmt(report.get("excluded_volume_pct", 0.0), 2) if report else "", r.excluded_text])
    for live in lives:
        in_um = live.diameter and live.diameter_unit == "um"
        writer.writerow([live.sample_id, live.condition, live.replicate or "", "live", f"{live.count:.0f}",
                         "", "", "", "", "", "", "", "", "", _fmt(live.diameter, 1) if in_um else "", "", _fmt(live.cv_percent, 2) if live.cv_percent else "",
                         "", "", _fmt(live.rate_hz, 1) if live.rate_hz else "", "", "", live.state, "", "", "", "", "", "", ""])
    return out.getvalue().encode("utf-8")


def _blank(value: Any) -> Any:
    return "" if value is None else value


def _cell(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value)
    return "" if value is None else value


# -- small helpers ---------------------------------------------------------------------

def local_time(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp


def _row_key(row: dict[str, Any]) -> tuple[str, str]:
    """A row's file: its id, or the sample it was written for when rows carry no file id."""
    return (str(row.get("engine") or ""),
            str(row.get("file_id") or row.get("item_id") or row.get("sample_id") or "sample"))


def _run_settings(stored: StoredResult, analysis: dict[str, Any], detection: dict[str, Any]) -> dict[str, Any]:
    settings = dict(stored.settings)
    for key in ("microns_per_pixel", "fps"):
        if analysis.get(key) not in {None, ""}:
            settings[key] = analysis[key]
    for key, name in (("k_sigma", "k_sigma"), ("satellite", "satellite_px"), ("min_area", "min_area"),
                      ("skip_left_pct", "skip_left_pct"), ("skip_right_pct", "skip_right_pct"),
                      ("gate_pct", "gate_pct")):
        if detection.get(key) not in {None, ""}:
            settings.setdefault(name, detection[key])
    return settings


def _values(row: dict[str, Any]) -> dict[str, Any]:
    values = row.get("values")
    return values if isinstance(values, dict) else {}


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fmt(value: Any, digits: int = 2) -> str:
    number = _num(value)
    if number is None:
        return str(value)
    if number == int(number) and digits <= 2:
        return str(int(number))
    return f"{number:.{digits}f}".rstrip("0").rstrip(".")


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _safe(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value) or "file"
