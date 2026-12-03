"""A recording measured in full, every frame, as `admet analyze` does, and set against its live QC.

The droplets the pipeline tracks are binned by the second of video they appear in: how many start
in it (the rate), their median diameter and their CV. The live QC rows of the run's data.csv sit on
the same axis through their video frame. The steady window is the longest stretch of whole seconds
whose rate is within 5% of the recording's median rate; its summary sets the volume per droplet the
water sensors give (M1 + M2 over the rate) against the volume of a sphere of the median diameter.

The size sequence: in the steady window, the droplets' lengths along the channel fall into a few
size groups (the modes of their length distribution, found from the data), named S, M, L by size.
The order the groups come in tells how the junction breaks the stream: runs of one size are
uniform breakup, S and L in turn are period-2 breakup. The alternation index is the share of
droplets in an adjacent S-L or L-S pair; it is followed second by second over the whole recording.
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
    geometry = result.get("droplet_geometry") or {}
    tracks = [track | ({"volume_nl": geometry[track["droplet_id"]]["volume_nl"]} if track.get("droplet_id") in geometry
                       else {}) for track in result["tracks"]]
    return {"tracks": tracks, "frames": int(result["frames_processed"]), "fps": pipeline._fps(),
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
