"""A recording measured in full, every frame, as `admet analyze` does, and set against its live QC.

The droplets the pipeline tracks are binned by the second of video they appear in: how many start
in it (the rate), their median diameter and their CV. The live QC rows of the run's data.csv sit on
the same axis through their video frame. The steady window is the longest stretch of whole seconds
whose rate is within 5% of the recording's median rate; its summary sets the volume per droplet the
water sensors give (M1 + M2 over the rate) against the volume of a sphere of the median diameter.
"""

from __future__ import annotations

import csv
import math
import tempfile
from pathlib import Path
from typing import Any, Callable

import numpy as np

STEADY_TOLERANCE = 0.05          # a steady second's rate is within this share of the median rate
TRACK_COLUMNS = ("droplet_id", "first_frame", "last_frame", "t_s", "mean_diameter_um", "length_px", "height_px",
                 "speed_mm_s")


def analyse_video(video: Path, fps: float, optics: dict[str, Any], wait: Callable[[], None],
                  progress: Callable[[float], None]) -> dict[str, Any]:
    """VIDEO measured by the droplet pipeline at FPS (0: the video's own). The scale is the optics'
    µm per px, unless the walls show on the pipeline's background and the optics know the channel's
    width. WAIT is called before each frame is read (it blocks while the analysis must pause);
    PROGRESS gets the percent done. The tracks, the frames, the fps and the scale used, and how."""
    from admet.engines.opencv.engine import pipeline_config
    from admet.engines.opencv.pipeline import DropletPipeline
    from admet.engines.opencv.scale import scale_from_background

    optics_scale = _positive(optics.get("microns_per_pixel"))
    width_um = _positive(optics.get("channel_width_um"))
    scale: dict[str, Any] = {"microns_per_pixel": optics_scale or 1.0,
                             "scale_source": "optics" if optics_scale else "none (no optics scale: px)"}
    with tempfile.TemporaryDirectory(prefix="admet-analysis-") as cache:
        config = pipeline_config({"video_path": str(video), "fps": fps or None,
                                  "microns_per_pixel": scale["microns_per_pixel"]}, cache_dir=Path(cache))
        config["processing"]["store_preview_frames"] = False
        pipeline = DropletPipeline(config)
        pipeline.set_video(str(video))

        def on_progress(percent: int, _message: str) -> None:
            if percent == 10 and width_um and pipeline.background is not None:
                found = scale_from_background(pipeline.background, width_um)
                if found:
                    scale.update(microns_per_pixel=found["microns_per_pixel"], scale_source="walls",
                                 wall_px=found["wall_px"], channel_width_um=width_um)
                    config["analysis"]["microns_per_pixel"] = found["microns_per_pixel"]
            progress(float(percent))

        pipeline.set_progress_callback(on_progress)
        reader = pipeline.video_reader
        read = reader.read_frame

        def gated_read() -> Any:
            wait()
            return read()

        reader.read_frame = gated_read
        result = pipeline.run()
    if "error" in result:
        raise RuntimeError(result["error"])
    return {"tracks": result["tracks"], "frames": int(result["frames_processed"]), "fps": pipeline._fps(),
            "frequency_hz": result.get("frequency_hz"), **scale}


def read_rows(path: Path) -> list[dict[str, str]]:
    """A run's data.csv as rows; none without one."""
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def write_tracks(tracks: list[dict[str, Any]], fps: float, out: Path) -> Path:
    """One row per tracked droplet, with the second of video it appeared in."""
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(TRACK_COLUMNS)
        for track in tracks:
            writer.writerow([track.get("droplet_id"), track.get("first_frame"), track.get("last_frame"),
                             f"{float(track.get('first_frame') or 0) / fps:.4f}" if fps else "",
                             *(_fixed(track.get(key)) for key in TRACK_COLUMNS[4:])])
    return out


def duration_s(tracks: list[dict[str, Any]], fps: float, frames: int) -> float:
    if frames > 0 and fps > 0:
        return frames / fps
    last = max((float(t.get("last_frame") or 0) for t in tracks), default=0.0)
    return (last + 1) / fps if fps > 0 else 0.0


def per_second(tracks: list[dict[str, Any]], fps: float, frames: int) -> list[dict[str, Any]]:
    """Each whole second of video (the only one when shorter): its start, end, how many droplets
    start in it per second, their median diameter and CV, %."""
    span = duration_s(tracks, fps, frames)
    if span <= 0 or fps <= 0:
        return []
    edges = [(float(i), float(i + 1)) for i in range(int(span))] or [(0.0, span)]
    starts = np.array([float(t.get("first_frame") or 0) / fps for t in tracks])
    diameters = np.array([float(t.get("mean_diameter_um") or 0.0) for t in tracks])
    bins = []
    for start, end in edges:
        inside = diameters[(starts >= start) & (starts < end)] if len(starts) else np.array([])
        bins.append({"start": start, "end": end, "rate": len(inside) / (end - start),
                     "diameter": float(np.median(inside)) if len(inside) else None, "cv": _cv(inside)})
    return bins


def qc_points(rows: list[dict[str, str]], fps: float) -> list[dict[str, Any]]:
    """The live QC rows taken during the video, at their second of video."""
    points = []
    for row in rows:
        frame = _number(row.get("frame"))
        if row.get("kind") != "qc" or frame is None or fps <= 0:
            continue
        points.append({"t": frame / fps, "rate": _number(row.get("rate_hz")), "diameter": _number(row.get("diameter")),
                       "cv": _number(row.get("cv_percent")), "unit": str(row.get("diameter_unit") or "px")})
    return points


def water_points(rows: list[dict[str, str]], fps: float) -> list[tuple[float, float]]:
    """The water flow (M1 + M2), µL/min, of each fluidics row taken during the video."""
    points = []
    for row in rows:
        frame = _number(row.get("frame"))
        flows = [_number(row.get(f"flow_{i}_ul_min")) for i in (1, 2)]
        if row.get("kind") == "qc" or frame is None or fps <= 0 or all(f is None for f in flows):
            continue
        points.append((frame / fps, sum(f for f in flows if f is not None)))
    return points


def steady_window(bins: list[dict[str, Any]]) -> tuple[float, float] | None:
    """The longest stretch of seconds whose rate is within 5% of the median rate; None without two such."""
    rates = np.array([b["rate"] for b in bins], dtype=float)
    if len(rates) < 2 or not np.any(rates > 0):
        return None
    median = float(np.median(rates[rates > 0]))
    steady = np.abs(rates - median) <= STEADY_TOLERANCE * median
    best, start = (0, 0), None
    for i, ok in enumerate([*steady, False]):
        if ok and start is None:
            start = i
        elif not ok and start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    return (bins[best[0]]["start"], bins[best[1] - 1]["end"]) if best[1] - best[0] >= 2 else None


def summarise(tracks: list[dict[str, Any]], rows: list[dict[str, str]], fps: float, frames: int) -> dict[str, Any]:
    """The whole recording and its steady window (the whole recording when none is found): droplets,
    rate, diameter, CV, the live QC's, and the volume per droplet from the water sensors against a
    sphere of the median diameter."""
    span = duration_s(tracks, fps, frames)
    bins = per_second(tracks, fps, frames)
    window = steady_window(bins)
    whole = _stats(tracks, rows, fps, 0.0, span)
    steady = _stats(tracks, rows, fps, *window) if window else dict(whole)
    overall = {key: whole[key] for key in ("droplets", "rate_hz", "diameter_median_um", "diameter_mean_um", "cv_percent")}
    return {"duration_s": round(span, 4), **overall,
            "steady": {"found": window is not None, "tolerance_percent": STEADY_TOLERANCE * 100, **steady}}


def _stats(tracks, rows, fps, start: float, end: float) -> dict[str, Any]:
    inside = [t for t in tracks if fps > 0 and start <= float(t.get("first_frame") or 0) / fps < end]
    diameters = np.array([float(t.get("mean_diameter_um") or 0.0) for t in inside])
    seconds = end - start
    rate = len(inside) / seconds if seconds > 0 else None
    median = float(np.median(diameters)) if len(diameters) else None
    water = [flow for t, flow in water_points(rows, fps) if start <= t <= end]
    water_flow = float(np.mean(water)) if water else None
    qc = [p for p in qc_points(rows, fps) if start <= p["t"] <= end]
    return {"start_s": round(start, 4), "end_s": round(end, 4), "droplets": len(inside), "rate_hz": _round(rate),
            "diameter_median_um": _round(median), "diameter_mean_um": _round(float(np.mean(diameters)) if len(diameters) else None),
            "cv_percent": _round(_cv(diameters)), "water_flow_ul_min": _round(water_flow),
            "volume_per_droplet_nl": _round(water_flow / 60.0 / rate * 1000.0 if water_flow is not None and rate else None),
            "sphere_volume_nl": _round(math.pi / 6.0 * median ** 3 / 1e6 if median else None),
            "live_qc": {"rows": len(qc), "rate_hz": _median(p["rate"] for p in qc),
                        "diameter": _median(p["diameter"] for p in qc), "cv_percent": _median(p["cv"] for p in qc),
                        "diameter_unit": next((p["unit"] for p in qc), "")}}


def _cv(values: np.ndarray) -> float | None:
    return float(np.std(values) / np.mean(values) * 100.0) if len(values) >= 2 and np.mean(values) > 0 else None


def _median(values: Any) -> float | None:
    values = [v for v in values if v is not None]
    return _round(float(np.median(values))) if values else None


def _round(value: float | None) -> float | None:
    return round(float(value), 4) if value is not None and math.isfinite(value) else None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _fixed(value: Any) -> str:
    number = _number(value)
    return f"{number:.4f}" if number is not None else ""
