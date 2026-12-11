from __future__ import annotations

from pathlib import Path
from typing import Any

from admet.core.engine import ActionSpec, ParamSchema, validate_action_settings
from admet.core.run import RunJob, RunResult

from .config import load_config
from .detection import CellposeDetection
from .metadata import folder_metadata
from .settings import CELLPOSE_SETTINGS


class CellposeAnalysisEngine:
    id = "cellpose"
    name = "Cellpose Image Analysis"

    def __init__(self, settings: ParamSchema) -> None:
        self.settings = settings
        self.actions = (
            ActionSpec(
                "run_analysis",
                "Run Analysis",
                "analysis",
                params=tuple(param.name for param in settings.params),
            ),
        )

    def run(self, job: RunJob) -> RunResult:
        if job.action != "run_analysis":
            raise ValueError(f"unsupported action for {self.id}: {job.action}")
        input_dir = _job_input(job, "input_dir", "input_dir")
        settings = dict(job.settings)
        settings["input_dir"] = str(input_dir)
        normalized = validate_action_settings(self.settings, self.actions, job.action, settings)
        rows, config, detector, row_count = self._process_input(
            str(input_dir),
            normalized,
            cache_dir=job.cache_dir,
            job=job,
        )
        return RunResult(
            job_id=job.id,
            engine=self.id,
            action=job.action,
            metadata={
                "row_count": row_count,
                "droplet_count": len(rows),
                "sample_id": Path(input_dir).name,
                "frames_processed": len({row["frame"] for row in rows}),
                "detect_inclusions": detector.detect_inclusions,
                "px_to_um": config["px_to_um"],
                "analysis_context": _analysis_context(config, detector),
                "configuration": config,
                "cache_dir": str(detector.cache.cache_dir) if detector.cache else None,
                "cache_hits": getattr(detector, "cache_hits", 0),
            },
        )

    def _process_input(
        self,
        input_dir: str,
        settings: dict[str, Any],
        *,
        cache_dir: Path | None,
        job: RunJob | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], CellposeDetection, int]:
        config = self._config_from_settings(settings, input_dir)
        detector = CellposeDetection(
            config,
            use_cache=settings.get("use_cache", True),
            detect_inclusions=True,                       # always counted; shown or not when the rows are read
            cache_dir=cache_dir,
        )
        rows = detector.run(
            input_dir,
            frame_limit=settings["frame_limit"],
            on_progress=job.progress if job is not None else None,
        )
        row_count = self._write_raw_rows(job, rows, config=config, detector=detector) if job is not None else 0
        return rows, config, detector, row_count

    def _config_from_settings(self, settings: dict[str, Any], input_dir: str | Path = "") -> dict[str, Any]:
        """The detection config: the scale as set, else as the images' metadata gives it, else the default."""
        config = load_config()
        metadata = folder_metadata(input_dir) if input_dir else {}
        config["px_to_um"] = settings.get("px_to_um") or metadata.get("pixel_size_um") or config["px_to_um"]
        config["metadata"] = image_positions(metadata)
        config.setdefault("cache", {})["enabled"] = settings.get("use_cache", True)
        return config

    def _write_raw_rows(
        self,
        job: RunJob | None,
        rows: list[dict[str, Any]],
        *,
        config: dict[str, Any],
        detector: CellposeDetection,
    ) -> int:
        if job is None or job.sink is None:
            return 0
        row_count = 0
        job.sink.write(
            {
                "job_id": job.id,
                "item_id": job.metadata.get("item_id", job.id),
                "file_id": job.metadata.get("file_id", ""),
                "engine": self.id,
                "kind": "run_context",
                "values": _analysis_context(config, detector),
            }
        )
        row_count += 1
        for row in rows:
            job.sink.write(
                {
                    "job_id": job.id,
                    "item_id": job.metadata.get("item_id", job.id),
                    "file_id": job.metadata.get("file_id", ""),
                    "engine": self.id,
                    "kind": "droplet",
                    "values": row,
                }
            )
            row_count += 1
        return row_count


def create_engine(settings: ParamSchema | None = None) -> CellposeAnalysisEngine:
    return CellposeAnalysisEngine(settings or CELLPOSE_SETTINGS)


def _job_input(job: RunJob, key: str, setting_key: str) -> Path:
    if key in job.inputs:
        return job.inputs[key]
    if setting_key in job.settings:
        return Path(str(job.settings[setting_key]))
    raise ValueError(f"{job.id} requires input {key!r} or setting {setting_key!r}")


def image_positions(metadata: dict[str, Any]) -> dict[str, Any]:
    """What the images' metadata says about where they were taken, kept with the analysis for later: the
    pixel size and, per frame number, the stage position and the field."""
    detector = CellposeDetection(use_cache=False)
    positions: dict[str, Any] = {}
    for name, found in (metadata.get("images") or {}).items():
        _z, frame = detector.parse_filename(name)
        if frame is not None and found.get("position_um"):
            positions[str(frame)] = {"position_um": found["position_um"], "field": found.get("field")}
    return {"pixel_size_um": metadata.get("pixel_size_um"), "positions": positions}


def _analysis_context(config: dict[str, Any], detector: CellposeDetection) -> dict[str, Any]:
    settings = config.get("settings", {})
    return {
        "px_to_um": config.get("px_to_um"),
        "metadata": config.get("metadata", {}),
        "detect_inclusions": detector.detect_inclusions,
        "use_inclusions": bool(settings.get("inclusions", True)),
        "use_poisson": bool(settings.get("poisson", True)),
        "bead_count": float(settings.get("count", 0.0) or 0.0),
        "dilution": int(settings.get("dilution", 0) or 0),
    }
