"""Run an acquired video through the same measurement pipeline used by Analyze."""
from __future__ import annotations

import json
from pathlib import Path

from admet.engines import create_engine_registry
from admet.engines.opencv.io import VideoReader
from admet.engines.opencv.settings import OPENCV_SETTINGS
from admet.workflows.analyze_runner import AnalyzeBatchRunner, AnalyzeTarget


def measure_recording(video, fps, optics, wait, progress, *, keep=None):
    home = video.parent.parent.parent
    reader = VideoReader(str(video))
    try:
        if not reader.open():
            raise ValueError(f"Could not open {video}")
        frames, rate = reader.total_frames, fps or reader.fps
    finally:
        reader.release()
    settings = OPENCV_SETTINGS.defaults()
    settings.pop("video_path", None)
    settings.update(end_frame=frames, fps=rate, channel_width_um=optics.get("channel_width_um") or 125.0,
                    microns_per_pixel=optics.get("microns_per_pixel") or 1.0)
    runner = AnalyzeBatchRunner(create_engine_registry("analyze"), results_dir=home / "analyze" / "results",
                                checkpoint=wait)
    measured, = runner.run([AnalyzeTarget(video, "opencv", video.stem, settings)], on_file_progress=progress).jobs
    if measured.status not in ("complete", "cached"):
        raise RuntimeError(f"Measurement {measured.status}: {video}")
    directory = Path(measured.result_dir)
    tracks, volumes = [], {}
    with (directory / "rows.jsonl").open(encoding="utf-8") as rows:
        for index, line in enumerate(rows):
            if index % 512 == 0:
                wait()
            row = json.loads(line)
            if row["kind"] == "track":
                tracks.append(row["values"])
            elif row["kind"] == "droplet_geometry":
                geometry = row["values"]
                volumes[geometry["droplet_id"]] = geometry.get("volume_nl")
    for track in tracks:
        track["volume_nl"] = volumes.get(track["droplet_id"], track.get("plug_volume_nl"))
    return {"result_id": directory.name, "tracks": tracks, "frames": frames, "fps": rate,
            "frequency_hz": measured.metadata.get("frequency_hz"), "channel_width_um": settings["channel_width_um"],
            "microns_per_pixel": settings["microns_per_pixel"], "scale_source": "recorded optics" if optics.get("microns_per_pixel") else "pixels"}
