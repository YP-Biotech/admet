"""A recording measured in full, every frame, as `admet analyze` does, and set against its live QC.

A droplet's size is L/w: its length along the channel over the channel's width. The droplets fill
the channel's width and only lengthen as they grow, so the projected diameter barely moves while the
volume does; it is kept as a secondary figure only. The droplets the pipeline tracks are binned by
the second of video they appear in: how many start in it (the rate), their median L/w with its
10-90 % band and the CV of their length. The live QC rows of the run's data.csv sit on the same axis
through their video frame. The steady window is the longest stretch of whole seconds whose rate is
within 5% of the recording's median rate. L, W and L/w come from the camera alone. The volume per
droplet the water sensors give (M1 + M2 over the rate, volume_sensor_nl) is secondary and unverified:
the sensors' zero offsets and scales are not checked, so it can be 10-20 % off (more at low water
flow); no size is derived from it. Phi is the water flow over the oil flow.

Steps: a stepped job's steps.json places each step on the video's clock; each is summarised from
3 s after its start to its end: its size, rate, phi, pressures, flows and sensor volume, and whether
it held steady: the drift of its per-second L/w (a straight line through it, % per 10 s) within 1 %
and the CV of L under 5 %.

The size sequence: in the steady window, the droplets' lengths along the channel fall into a few
size groups (the modes of their length distribution, found from the data), named S, M, L by size.
The order the groups come in tells how the junction breaks the stream: runs of one size are
uniform breakup, S and L in turn are period-2 breakup. The alternation index is the share of
droplets in an adjacent S-L or L-S pair; it is followed second by second over the whole recording.
"""

from __future__ import annotations

import csv
import json
import math
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np

CHUNK_S = 20.0                   # video measured, and kept, at a time
MIN_CHUNK_FRAMES = 4000
OVERLAP_S = 0.1                  # a chunk's run starts and ends this much beyond it
MIN_OVERLAP_FRAMES = 64
STEADY_TOLERANCE = 0.05          # a steady second's rate is within this share of the median rate
TRACK_COLUMNS = ("droplet_id", "first_frame", "last_frame", "t_s", "length_um", "width_um", "l_over_w", "volume_nl",
                 "mean_diameter_um", "length_px", "height_px", "speed_mm_s")
STEP_SKIP_S = 3.0                # a step is read from this long after its start
STEADY_DRIFT_PERCENT = 1.0       # a steady step's L/w drifts less than this per 10 s
STEADY_CV_PERCENT = 5.0          # and the CV of its lengths is under this
MIN_BIN_DROPLETS = 3             # droplets a second needs for its L/w
STEP_COLUMNS = ("step", "start_s", "end_s", "length_um", "width_um", "l_over_w", "cv_length_percent",
                "drift_percent_per_10s", "rate_hz", "droplets", "phi", "oil_mbar", "m1_mbar", "m2_mbar", "oil_ul_min",
                "m1_ul_min", "m2_ul_min", "volume_sensor_nl", "steady")
LENGTH_BIN_PX = 0.25             # the length histogram the size groups are found on
LENGTH_SMOOTH_PX = 1.0           # its Gaussian smoothing
MODE_SPACING_PX = 2.0            # two size groups are at least this far apart
MODE_PROMINENCE = 0.1            # a mode stands out by this share of the highest one
MIN_GROUP_SHARE = 0.05           # of the droplets in each size group
MAX_GROUPS = 4
MIN_SEQUENCE = 20                # droplets needed before groups are looked for
TOP_SEQUENCES = 6
STRIP = 200                      # consecutive droplets shown as the sequence strip


def analyse_video(video: Path, fps: float, optics: dict[str, Any], wait: Callable[[], None],
                  progress: Callable[..., None], *, keep: Path | None = None,
                  chunk_frames: int | None = None) -> dict[str, Any]:
    """VIDEO measured by the droplet pipeline at FPS (0: the video's own). The scale is the optics'
    µm per px, unless the walls show on the pipeline's background and the optics know the channel's
    width. WAIT is called before each frame is read (it blocks while the analysis must pause, and
    raises to stop it); PROGRESS gets the percent done, the chunk under way and how many chunks there
    are. The tracks, the frames, the fps and the
    scale used, and how.

    The video is measured in chunks of CHUNK_S s (CHUNK_FRAMES frames when given) against one
    background built over the whole video. Each chunk's run starts a little before it, so the
    droplets crossing its start are tracked already, and ends as far after it, so its last ones
    finish; it keeps the droplets that first appear within it. With KEEP, each finished chunk's
    tracks are kept in that folder, and a later call for the same video goes on after them."""
    from admet.engines.opencv.engine import pipeline_config
    from admet.engines.opencv.pipeline import DropletPipeline
    from admet.engines.opencv.scale import scale_from_background

    optics_scale = _positive(optics.get("microns_per_pixel"))
    width_um = _positive(optics.get("channel_width_um"))
    scale: dict[str, Any] = {"microns_per_pixel": optics_scale or 1.0,
                             "scale_source": "optics" if optics_scale else "none (no optics scale: px)",
                             "channel_width_um": width_um}
    with tempfile.TemporaryDirectory(prefix="admet-analysis-") as cache:
        config = pipeline_config({"video_path": str(video), "fps": fps or None,
                                  "microns_per_pixel": scale["microns_per_pixel"]}, cache_dir=Path(cache))
        config["processing"]["store_preview_frames"] = False
        whole = DropletPipeline(config)
        whole.set_video(str(video))
        try:
            if not whole.video_reader.open():
                raise RuntimeError("Failed to open video")
            total = int(whole.video_reader.total_frames)
            if not whole._compute_background():
                raise RuntimeError("Background extraction failed")
        finally:
            whole.video_reader.release()
        rate = whole._fps()
        if width_um:
            found = scale_from_background(whole.background, width_um)
            if found:
                scale.update(microns_per_pixel=found["microns_per_pixel"], scale_source="walls",
                             wall_px=found["wall_px"])
                config["analysis"]["microns_per_pixel"] = found["microns_per_pixel"]
        size = int(chunk_frames or max(MIN_CHUNK_FRAMES, round(CHUNK_S * rate)))
        overlap = max(MIN_OVERLAP_FRAMES, round(OVERLAP_S * rate))
        chunks = [(start, min(start + size, total)) for start in range(0, total, size)]
        mark = {**_video_mark(video), "frames": total, "chunk_frames": size, "overlap": overlap,
                "chunks": len(chunks)}
        done = _kept_chunks(keep, mark) if keep is not None else []
        progress(100.0 * len(done) / len(chunks) if chunks else 0.0, min(len(done) + 1, len(chunks)), len(chunks))

        for index in range(len(done), len(chunks)):
            start, end = chunks[index]
            config["video"] = {"start_frame": max(start - overlap, 0), "end_frame": min(end + overlap, total)}
            pipeline = DropletPipeline(config)
            pipeline.background = whole.background
            pipeline.set_video(str(video))
            pipeline.set_progress_callback(lambda percent, _message, index=index: progress(
                100.0 * (index + max(percent - 10, 0) / 90) / len(chunks), index + 1, len(chunks)))
            reader = pipeline.video_reader
            read = reader.read_frame

            def gated_read(read: Callable[[], Any] = read) -> Any:
                wait()
                return read()

            reader.read_frame = gated_read
            try:
                result = pipeline.run()
            finally:
                reader.release()
            if "error" in result:
                raise RuntimeError(result["error"])
            geometry = result.get("droplet_geometry") or {}
            tracks = [track | ({"volume_nl": geometry[track["droplet_id"]]["volume_nl"]}
                               if track.get("droplet_id") in geometry else {})
                      for track in result["tracks"] if start <= track["first_frame"] < end]
            found = json.loads(json.dumps({"tracks": tracks, "frames": end - start,
                                           "frequency_hz": result.get("frequency_hz")}, default=_plain))
            if keep is not None:
                _atomic_write(keep / f"chunk_{index:05d}.json", json.dumps(found))
                _atomic_write(keep / "progress.json", json.dumps(mark | {"done": index + 1, "last_frame": end}))
            done.append(found)
    tracks = [track for chunk in done for track in chunk["tracks"]]
    for number, track in enumerate(tracks, 1):
        track["droplet_id"] = track["track_id"] = number
    frames = sum(int(chunk["frames"]) for chunk in done)
    rates = [(float(chunk["frequency_hz"]), int(chunk["frames"])) for chunk in done if chunk.get("frequency_hz")]
    frequency = sum(r * n for r, n in rates) / sum(n for _, n in rates) if rates else None
    return {"tracks": tracks, "frames": frames, "fps": rate, "frequency_hz": frequency, "chunks": len(chunks), **scale}


def kept_share(keep: Path) -> float:
    """The share of a video's analysis kept in KEEP (see analyse_video), 0 to 1."""
    try:
        mark = json.loads((keep / "progress.json").read_text(encoding="utf-8"))
        return min(int(mark["done"]) / int(mark["chunks"]), 1.0) if int(mark["chunks"]) else 0.0
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def _video_mark(video: Path) -> dict[str, Any]:
    stat = video.stat()
    return {"video": video.name, "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _kept_chunks(keep: Path, mark: dict[str, Any]) -> list[dict[str, Any]]:
    """The chunks kept in KEEP for the video and chunking MARK names; none, and KEEP emptied, when
    they are of another video, chunked otherwise or unreadable."""
    try:
        saved = json.loads((keep / "progress.json").read_text(encoding="utf-8"))
        if {key: saved.get(key) for key in mark} == mark:
            return [json.loads((keep / f"chunk_{i:05d}.json").read_text(encoding="utf-8"))
                    for i in range(int(saved["done"]))]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    shutil.rmtree(keep, ignore_errors=True)
    keep.mkdir(parents=True, exist_ok=True)
    return []


def _atomic_write(path: Path, text: str) -> None:
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _plain(value: Any) -> Any:
    return value.item() if hasattr(value, "item") else str(value)


def read_rows(path: Path) -> list[dict[str, str]]:
    """A run's data.csv as rows; none without one."""
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def write_tracks(tracks: list[dict[str, Any]], fps: float, out: Path, *, microns_per_pixel: float = 1.0,
                 channel_width_um: float | None = None) -> Path:
    """One row per tracked droplet, with the second of video it appeared in, its length and width
    (µm) and L/w; the confined volume when the pipeline gives one."""
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(TRACK_COLUMNS)
        for track in tracks:
            sizes = {"length_um": length_um(track, microns_per_pixel),
                     "width_um": _times(_positive(track.get("height_px")), microns_per_pixel),
                     "l_over_w": l_over_w(track, microns_per_pixel, channel_width_um)}
            writer.writerow([track.get("droplet_id"), track.get("first_frame"), track.get("last_frame"),
                             f"{float(track.get('first_frame') or 0) / fps:.4f}" if fps else "",
                             *(_fixed(sizes[key] if key in sizes else track.get(key)) for key in TRACK_COLUMNS[4:])])
    return out


def length_um(track: dict[str, Any], microns_per_pixel: float = 1.0) -> float | None:
    """A droplet's length along the channel, µm."""
    return _times(track_length(track), microns_per_pixel)


def l_over_w(track: dict[str, Any], microns_per_pixel: float = 1.0,
             channel_width_um: float | None = None) -> float | None:
    """A droplet's length over the channel's width; None without the width."""
    length = length_um(track, microns_per_pixel)
    return length / channel_width_um if length is not None and channel_width_um else None


def duration_s(tracks: list[dict[str, Any]], fps: float, frames: int) -> float:
    if frames > 0 and fps > 0:
        return frames / fps
    last = max((float(t.get("last_frame") or 0) for t in tracks), default=0.0)
    return (last + 1) / fps if fps > 0 else 0.0


def per_second(tracks: list[dict[str, Any]], fps: float, frames: int, *, microns_per_pixel: float = 1.0,
               channel_width_um: float | None = None) -> list[dict[str, Any]]:
    """Each whole second of video (the only one when shorter): its start, end, how many droplets
    start in it per second, their median length (µm) and L/w with its 10th and 90th percentiles,
    and the CV of their length, %."""
    span = duration_s(tracks, fps, frames)
    if span <= 0 or fps <= 0:
        return []
    edges = [(float(i), float(i + 1)) for i in range(int(span))] or [(0.0, span)]
    starts = np.array([float(t.get("first_frame") or 0) / fps for t in tracks])
    lengths = np.array([length_um(t, microns_per_pixel) or np.nan for t in tracks])
    bins = []
    for start, end in edges:
        inside = (starts >= start) & (starts < end) if len(starts) else np.zeros(0, bool)
        bins.append({"start": start, "end": end, "rate": int(inside.sum()) / (end - start),
                     **_spread(lengths[inside], channel_width_um)})
    return bins


def _spread(lengths: np.ndarray, width: float | None) -> dict[str, Any]:
    """The median length, the median L/w with its 10th and 90th percentiles, and the CV of the lengths."""
    lengths = lengths[np.isfinite(lengths)]
    if len(lengths) < MIN_BIN_DROPLETS:
        return {"length": None, "lw": None, "lw_lo": None, "lw_hi": None, "cv": _cv(lengths)}
    low, middle, high = (float(np.percentile(lengths, q)) for q in (10, 50, 90))
    return {"length": middle, "lw": middle / width if width else None, "lw_lo": low / width if width else None,
            "lw_hi": high / width if width else None, "cv": _cv(lengths)}


def qc_points(rows: list[dict[str, str]], fps: float) -> list[dict[str, Any]]:
    """The live QC rows taken during the video, at their second of video."""
    points = []
    for row in rows:
        frame = _number(row.get("frame"))
        if row.get("kind") != "qc" or frame is None or fps <= 0:
            continue
        points.append({"t": frame / fps, "rate": _number(row.get("rate_hz")), "diameter": _number(row.get("diameter")),
                       "cv": _number(row.get("cv_percent")), "unit": str(row.get("diameter_unit") or "px"),
                       "lw": _number(row.get("l_over_w")), "cv_length": _number(row.get("cv_length_percent"))})
    return points


def fluidics_points(rows: list[dict[str, str]], fps: float) -> list[dict[str, Any]]:
    """Each fluidics row taken during the video at its second of video: the three channels'
    pressures (mbar) and flows (µL/min), oil first, None where not read."""
    points = []
    for row in rows:
        frame = _number(row.get("frame"))
        if row.get("kind") == "qc" or frame is None or fps <= 0:
            continue
        points.append({"t": frame / fps, "pressures": [_number(row.get(f"pressure_{i}_mbar")) for i in range(3)],
                       "flows": [_number(row.get(f"flow_{i}_ul_min")) for i in range(3)]})
    return points


def read_steps(path: Path) -> dict[str, Any] | None:
    """A stepped job's steps.json; None without one or when unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def video_steps(document: dict[str, Any] | None, first_frame_at: str | None, span: float) -> list[dict[str, Any]]:
    """The steps of a stepped job's steps.json on the video's clock: each step's name, values, and
    its start and end in seconds of video, from its wall-clock start and end against the video's
    first frame (both read on the rig computer's clock), else its seconds from the recording's
    start. Only the steps that overlap the video's SPAN seconds."""
    first = _when(first_frame_at)
    found: list[dict[str, Any]] = []
    for step in (document or {}).get("steps") or []:
        began, ended = _when(step.get("started_at")), _when(step.get("ended_at"))
        if first is not None and began is not None and ended is not None:
            start, end = (began - first).total_seconds(), (ended - first).total_seconds()
        else:
            start, end = _number(step.get("start_s")), _number(step.get("end_s"))
        if start is None or end is None or end <= max(start, 0.0) or start >= span:
            continue
        found.append({"name": str(step.get("name") or f"step {len(found) + 1}"), "values": step.get("values"),
                      "start_s": round(start, 3), "end_s": round(end, 3)})
    return found


def step_rows(tracks: list[dict[str, Any]], rows: list[dict[str, str]], fps: float, steps: list[dict[str, Any]], *,
              microns_per_pixel: float = 1.0, channel_width_um: float | None = None) -> list[dict[str, Any]]:
    """Each step from 3 s after its start to its end: its L, W, L/w, CV of L, the drift of its
    per-second L/w (% per 10 s) and whether it held steady (drift within 1 % per 10 s and CV of L
    under 5 %); its rate, droplets, phi, pressures, flows and the sensor-based volume per droplet."""
    found = []
    fluid = fluidics_points(rows, fps)
    for step in steps:
        start, end = step["start_s"] + STEP_SKIP_S, step["end_s"]
        if end <= start:
            continue
        stats = _stats(tracks, rows, fps, start, end, microns_per_pixel, channel_width_um)
        inside = [p for p in fluid if start <= p["t"] < end]
        pressures = [_mean(p["pressures"][i] for p in inside) for i in range(3)]
        flows = [_mean(p["flows"][i] for p in inside) for i in range(3)]
        drift = _drift(tracks, fps, start, end, microns_per_pixel)
        cv = stats["cv_length_percent"]
        found.append({"step": step["name"], "values": step.get("values"), "start_s": round(start, 3),
                      "end_s": round(end, 3),
                      **{key: stats[key] for key in ("length_um", "width_um", "l_over_w", "cv_length_percent")},
                      "drift_percent_per_10s": drift,
                      "steady": bool(drift is not None and cv is not None and abs(drift) < STEADY_DRIFT_PERCENT
                                     and cv < STEADY_CV_PERCENT),
                      **{key: stats[key] for key in ("rate_hz", "droplets", "phi")},
                      "oil_mbar": pressures[0], "m1_mbar": pressures[1], "m2_mbar": pressures[2],
                      "oil_ul_min": flows[0], "m1_ul_min": flows[1], "m2_ul_min": flows[2],
                      "volume_sensor_nl": stats["volume_sensor_nl"]})
    return found


def write_steps(steps: list[dict[str, Any]], out: Path) -> Path:
    """The per-step summaries as CSV, one row per step."""
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(STEP_COLUMNS)
        for step in steps:
            writer.writerow([step["step"], *(step[key] if key == "droplets" else _fixed(step[key])
                                             for key in STEP_COLUMNS[1:-1]), int(step["steady"])])
    return out


def _drift(tracks: list[dict[str, Any]], fps: float, start: float, end: float, scale: float) -> float | None:
    """The slope of the per-second median length (so of L/w) over START..END, % of its mean per
    10 s; None with fewer than three seconds holding droplets enough."""
    if fps <= 0:
        return None
    seconds: dict[int, list[float]] = {}
    for track in tracks:
        t, length = float(track.get("first_frame") or 0) / fps, length_um(track, scale)
        if start <= t < end and length is not None:
            seconds.setdefault(int(t - start), []).append(length)
    points = [(k + 0.5, float(np.median(v))) for k, v in sorted(seconds.items()) if len(v) >= MIN_BIN_DROPLETS]
    if len(points) < 3:
        return None
    x, y = np.array(points).T
    return _round(float(np.polyfit(x, y, 1)[0]) * 10.0 / float(np.mean(y)) * 100.0)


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


def summarise(tracks: list[dict[str, Any]], rows: list[dict[str, str]], fps: float, frames: int, *,
              microns_per_pixel: float = 1.0, channel_width_um: float | None = None,
              steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The whole recording and its steady window (the whole recording when none is found): L, W,
    L/w, CV of L, rate, droplets, phi, the sensor-based volume per droplet and the live QC's; and
    each of STEPS (on the video's clock, see video_steps) when given."""
    span = duration_s(tracks, fps, frames)
    sizes = {"microns_per_pixel": microns_per_pixel, "channel_width_um": channel_width_um}
    window = steady_window(per_second(tracks, fps, frames, **sizes))
    whole = _stats(tracks, rows, fps, 0.0, span, microns_per_pixel, channel_width_um)
    steady = _stats(tracks, rows, fps, *window, microns_per_pixel, channel_width_um) if window else dict(whole)
    overall = {key: whole[key] for key in ("length_um", "width_um", "l_over_w", "cv_length_percent", "rate_hz",
                                           "droplets", "phi", "volume_sensor_nl", "projected_diameter_um")}
    return {"duration_s": round(span, 4), **overall,
            "steady": {"found": window is not None, "tolerance_percent": STEADY_TOLERANCE * 100, **steady},
            "steps": step_rows(tracks, rows, fps, steps or [], **sizes)}


def _stats(tracks: list[dict[str, Any]], rows: list[dict[str, str]], fps: float, start: float, end: float,
           scale: float = 1.0, width: float | None = None) -> dict[str, Any]:
    inside = [t for t in tracks if fps > 0 and start <= float(t.get("first_frame") or 0) / fps < end]
    lengths = np.array([v for v in (length_um(t, scale) for t in inside) if v is not None])
    seconds = end - start
    rate = len(inside) / seconds if seconds > 0 else None
    length = float(np.median(lengths)) if len(lengths) else None
    fluid = [p for p in fluidics_points(rows, fps) if start <= p["t"] < end]
    water = [sum(f for f in p["flows"][1:] if f is not None) for p in fluid if any(f is not None for f in p["flows"][1:])]
    water_flow = float(np.mean(water)) if water else None
    oil = _mean(p["flows"][0] for p in fluid)
    qc = [p for p in qc_points(rows, fps) if start <= p["t"] <= end]
    return {"start_s": round(start, 4), "end_s": round(end, 4),
            "length_um": _round(length), "width_um": _median(_times(_positive(t.get("height_px")), scale) for t in inside),
            "l_over_w": _round(length / width if length is not None and width else None),
            "cv_length_percent": _round(_cv(lengths)), "rate_hz": _round(rate), "droplets": len(inside),
            "phi": _round(water_flow / oil if water_flow is not None and oil else None),
            "volume_sensor_nl": _round(water_flow / 60.0 / rate * 1000.0 if water_flow is not None and rate else None),
            "water_flow_ul_min": _round(water_flow), "oil_flow_ul_min": oil,
            "projected_diameter_um": _median(_positive(t.get("mean_diameter_um")) for t in inside),
            "live_qc": {"rows": len(qc), "rate_hz": _median(p["rate"] for p in qc),
                        "l_over_w": _median(p["lw"] for p in qc), "cv_length_percent": _median(p["cv_length"] for p in qc),
                        "diameter": _median(p["diameter"] for p in qc), "cv_percent": _median(p["cv"] for p in qc),
                        "diameter_unit": next((p["unit"] for p in qc), "")}}


def track_length(track: dict[str, Any]) -> float | None:
    """A droplet's length along the channel, px: to a fraction of a pixel when measured so."""
    return _positive(track.get("length_subpx")) or _positive(track.get("length_px"))


def length_modes(lengths: np.ndarray) -> list[float]:
    """The size groups' centres, px, smallest first: the modes of the smoothed length histogram that
    stand out, lie 2 px apart at least and hold 5% of the droplets each; at most four, one when the
    lengths show no clear groups."""
    lengths = np.asarray(lengths, dtype=float)
    lengths = lengths[np.isfinite(lengths)]
    if len(lengths) == 0:
        return []
    if len(lengths) < MIN_SEQUENCE:
        return [float(np.median(lengths))]
    low, high = float(np.min(lengths)) - 4 * LENGTH_SMOOTH_PX, float(np.max(lengths)) + 4 * LENGTH_SMOOTH_PX
    counts, edges = np.histogram(lengths, bins=np.arange(low, high + LENGTH_BIN_PX, LENGTH_BIN_PX))
    centres = (edges[:-1] + edges[1:]) / 2
    sigma = LENGTH_SMOOTH_PX / LENGTH_BIN_PX
    kernel = np.exp(-0.5 * (np.arange(-int(4 * sigma), int(4 * sigma) + 1) / sigma) ** 2)
    smooth = np.convolve(counts, kernel / kernel.sum(), mode="same")
    peaks = [i for i in range(1, len(smooth) - 1) if smooth[i] > smooth[i - 1] and smooth[i] >= smooth[i + 1]]
    peaks = [i for i in peaks if _prominence(smooth, i) >= MODE_PROMINENCE * float(smooth.max())]
    kept: list[int] = []
    for i in sorted(peaks, key=lambda i: -smooth[i]):
        if all(abs(centres[i] - centres[j]) >= MODE_SPACING_PX for j in kept):
            kept.append(i)
    modes = sorted(float(centres[i]) for i in kept[:MAX_GROUPS]) or [float(np.median(lengths))]
    while len(modes) > 1:                          # a group too small to be one goes to its neighbours
        shares = np.bincount(_nearest(lengths, modes), minlength=len(modes)) / len(lengths)
        if shares.min() >= MIN_GROUP_SHARE:
            break
        del modes[int(np.argmin(shares))]
    return modes


def group_names(count: int) -> list[str]:
    return {1: ["M"], 2: ["S", "L"], 3: ["S", "M", "L"]}.get(count, [f"G{i + 1}" for i in range(count)])


def sequence_analysis(tracks: list[dict[str, Any]], fps: float, frames: int,
                      microns_per_pixel: float = 1.0) -> dict[str, Any]:
    """The droplets' size groups in the steady window (the whole recording without one) and the
    order they come in: each group's share, length, speed, diameter and volume, the transitions
    against chance, the commonest runs of four, the alternation index there and per second over
    the whole recording, and (with three groups) the S + L volume over twice M's."""
    window = steady_window(per_second(tracks, fps, frames)) or (0.0, duration_s(tracks, fps, frames))
    measured = sorted((t for t in tracks if track_length(t) is not None), key=lambda t: float(t.get("first_frame") or 0))
    inside = [t for t in measured if fps > 0 and window[0] <= float(t.get("first_frame") or 0) / fps < window[1]]
    modes = length_modes(np.array([track_length(t) for t in inside]))
    result: dict[str, Any] = {"window_s": [round(window[0], 4), round(window[1], 4)], "droplets": len(inside),
                              "groups": [], "uniform": len(modes) <= 1, "strip": []}
    if not modes:
        return result | {"alternation_index": None, "alternation_per_second": []}
    names = group_names(len(modes))
    labels = _nearest(np.array([track_length(t) for t in inside]), modes)
    count = len(modes)
    shares = np.bincount(labels, minlength=count) / len(labels)
    for g, name in enumerate(names):
        members = [t for t, label in zip(inside, labels) if label == g]
        volumes = [v for v in (_volume_nl(t, microns_per_pixel) for t in members) if v is not None]
        result["groups"].append({
            "name": name, "mode_px": round(modes[g], 3), "share": _round(float(shares[g])), "droplets": len(members),
            "length_px": _median(track_length(t) for t in members),
            "height_px": _median(_number(t.get("height_px")) for t in members),
            "speed_mm_s": _median(_number(t.get("speed_mm_s")) for t in members),
            "diameter_um": _median(_number(t.get("mean_diameter_um")) for t in members),
            "volume_nl": _round(float(np.median(volumes)), 6) if volumes else None})
    result["volume_source"] = ("the pipeline's confined volume" if any(t.get("volume_nl") is not None for t in inside)
                               else "a plug of the droplet's length in a square channel of its height")
    pairs = np.zeros((count, count))
    for a, b in zip(labels[:-1], labels[1:]):
        pairs[a, b] += 1
    starts = pairs.sum(axis=1, keepdims=True)
    observed = np.divide(pairs, starts, out=np.zeros_like(pairs), where=starts > 0)
    expected_counts = starts * shares[None, :]
    filled = expected_counts > 0
    chi2 = float(np.sum((pairs[filled] - expected_counts[filled]) ** 2 / expected_counts[filled]))
    repeats, expected_repeats = float(np.trace(pairs)), float(np.sum(starts[:, 0] * shares))
    result["transitions"] = {
        "from_to": {names[a]: {names[b]: _round(float(observed[a, b])) for b in range(count)} for a in range(count)},
        "if_random": {names[b]: _round(float(shares[b])) for b in range(count)},
        "chi_square": _round(chi2), "dof": (count - 1) ** 2,
        "repeat_ratio": _round(repeats / expected_repeats) if expected_repeats > 0 else None,
        "order_score": _round(1 - repeats / expected_repeats) if expected_repeats > 0 else None}
    runs: dict[str, int] = {}
    for i in range(len(labels) - 3):
        key = "".join(names[g][0] if count <= 3 else names[g] + " " for g in labels[i:i + 4]).strip()
        runs[key] = runs.get(key, 0) + 1
    total = max(len(labels) - 3, 1)
    result["top_sequences"] = [
        {"sequence": key, "count": n, "share": _round(n / total),
         "if_random": _round(float(np.prod([shares[names.index(c)] for c in key])) if count <= 3 else None)}
        for key, n in sorted(runs.items(), key=lambda item: -item[1])[:TOP_SEQUENCES]]
    result["alternation_index"] = _round(float(np.mean(_alternating(labels, count)))) if len(labels) else None
    everyone = _nearest(np.array([track_length(t) for t in measured]), modes)
    marks = _alternating(everyone, count)
    seconds = np.array([float(t.get("first_frame") or 0) / fps for t in measured]) if fps > 0 else np.array([])
    result["alternation_per_second"] = [
        {"start": b["start"], "end": b["end"],
         "index": _round(float(np.mean(marks[(seconds >= b["start"]) & (seconds < b["end"])])))
         if np.any((seconds >= b["start"]) & (seconds < b["end"])) else None}
        for b in per_second(tracks, fps, frames)]
    if count == 3:
        volume = [group["volume_nl"] for group in result["groups"]]
        length = [group["length_px"] for group in result["groups"]]
        result["s_plus_l_over_2m"] = {
            "volume": _round((volume[0] + volume[2]) / (2 * volume[1])) if None not in volume and volume[1] else None,
            "length": _round((length[0] + length[2]) / (2 * length[1])) if None not in length and length[1] else None}
    middle = max(0, len(labels) // 2 - STRIP // 2)
    result["strip"] = [names[g] for g in labels[middle:middle + STRIP]]
    return result


def _prominence(values: np.ndarray, index: int) -> float:
    height = float(values[index])
    left = right = height
    for i in range(index - 1, -1, -1):
        if values[i] > height:
            break
        left = min(left, float(values[i]))
    for i in range(index + 1, len(values)):
        if values[i] > height:
            break
        right = min(right, float(values[i]))
    return height - max(left, right)


def _nearest(lengths: np.ndarray, modes: list[float]) -> np.ndarray:
    if len(lengths) == 0:
        return np.zeros(0, dtype=int)
    return np.argmin(np.abs(np.asarray(lengths, dtype=float)[:, None] - np.asarray(modes)[None, :]), axis=1)


def _alternating(labels: np.ndarray, count: int) -> np.ndarray:
    """Each droplet in an adjacent pair of the smallest and the largest group: 1, else 0."""
    labels = np.asarray(labels)
    marks = np.zeros(len(labels))
    if count < 2 or len(labels) < 2:
        return marks
    pair = ((labels[:-1] == 0) & (labels[1:] == count - 1)) | ((labels[:-1] == count - 1) & (labels[1:] == 0))
    marks[:-1][pair] = 1
    marks[1:][pair] = 1
    return marks


def _volume_nl(track: dict[str, Any], scale: float) -> float | None:
    """The pipeline's confined volume when it has one, else a plug of the droplet's length in a
    square channel as wide as the droplet is high (a capsule; an ellipsoid when shorter)."""
    given = _positive(track.get("volume_nl"))
    if given:
        return given
    length, height = track_length(track), _positive(track.get("height_px"))
    if not length or not height:
        return None
    length, width = length * scale, height * scale
    cross = math.pi / 4 * width * width
    volume = cross * (length - width / 3) if length >= width else math.pi / 6 * length * width * width
    return volume / 1e6


def _mean(values: Any) -> float | None:
    values = [v for v in values if v is not None]
    return _round(float(np.mean(values))) if values else None


def _times(value: float | None, scale: float) -> float | None:
    return value * scale if value is not None else None


def _when(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text)) if text else None
    except ValueError:
        return None


def _cv(values: np.ndarray) -> float | None:
    return float(np.std(values) / np.mean(values) * 100.0) if len(values) >= 2 and np.mean(values) > 0 else None


def _median(values: Any) -> float | None:
    values = [v for v in values if v is not None]
    return _round(float(np.median(values))) if values else None


def _round(value: float | None, digits: int = 4) -> float | None:
    return round(float(value), digits) if value is not None and math.isfinite(value) else None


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
