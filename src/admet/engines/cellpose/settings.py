from __future__ import annotations

from admet.core.engine import Param, ParamKind, ParamSchema


CELLPOSE_SETTINGS = ParamSchema(
    (
        Param("input_dir", "Input Directory", ParamKind.PATH, default="", required=True),
        Param("px_to_um", "Pixels To Microns", ParamKind.FLOAT, default=None, minimum=0.0,
              description="µm per pixel; unset, the images' own metadata (OME PhysicalSizeX), else 1.14"),
        Param("frame_limit", "Frame Limit", ParamKind.INTEGER, default=None),
        Param("detect_inclusions", "Detect Inclusions", ParamKind.BOOLEAN, default=True),
    )
)
