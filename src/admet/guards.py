"""The two generation checks: the session's drift (on by default) and the walls' displacement (only
when asked for, ``guards={"walls": 8}``). A trip rests the chip and hands over to the person at the rig."""
from __future__ import annotations

import statistics
import time
from collections import deque
from datetime import datetime
from typing import Any


class GuardTrip(Exception):
    def __init__(self, field: str, reason: str, value: float) -> None:
        super().__init__(reason)
        self.event = {"check": field, "why": reason, "value": value, "action": ["pause"],
                      "at": datetime.now().isoformat(timespec="milliseconds")}


class Guard:
    def __init__(self, engine: Any, session: dict, overrides: dict, record: bool) -> None:
        settings = {**((session.get("details") or {}).get("guards") or {}), **overrides}
        self.engine = engine
        self.limits = {}
        self.wall_hold = 3.0
        for field, default, limit in (("walls", None, 8.0), ("drift", 10.0, 10.0)):
            value = settings.get(field, default)
            if value is False or value is None or (field == "walls" and not record):
                continue
            if isinstance(value, dict):
                if field == "walls":
                    self.wall_hold = float(value.get("hold_s", self.wall_hold))
                value = value.get("limit", limit)
            self.limits[field] = limit if value is True else float(value)
        self.frames = deque(maxlen=5)
        self.last_frame = None
        self.reference = None
        self.samples = []
        self.started = None
        self.off_since = None

    def check(self) -> None:
        if "walls" not in self.limits:
            return
        from admet.engines.opencv.detection import percentile_background
        from admet.engines.opencv.scale import wall_rows

        now = time.monotonic()
        frame = self.engine.preview_frame()
        if (frame is None or frame is self.last_frame or frame.ndim not in (2, 3) or
                not frame.size or (frame.ndim == 3 and frame.shape[2] not in (3, 4))):
            self.off_since = None
            return
        self.last_frame = frame
        if self.frames and self.frames[-1].shape != frame.shape[:2]:
            self.frames.clear()
            self.samples.clear()
            self.started = self.reference = self.off_since = None
        self.frames.append(gray(frame))
        if len(self.frames) < self.frames.maxlen:
            return
        walls = wall_rows(percentile_background(list(self.frames)))
        if walls is None:
            self.off_since = None
            return
        if self.reference is None:
            self.started = now if self.started is None else self.started
            self.samples.append(walls)
            if now - self.started >= 2 and len(self.samples) >= 3:
                self.reference = tuple(statistics.median(values) for values in zip(*self.samples))
                self.samples.clear()
            return
        offset = max(abs(a - b) for a, b in zip(walls, self.reference))
        if offset <= self.limits["walls"]:
            self.off_since = None
            return
        self.off_since = now if self.off_since is None else self.off_since
        if now - self.off_since >= self.wall_hold:
            raise GuardTrip("walls", f"channel wall displaced by {offset:.1f} px", offset)


def gray(frame: Any) -> Any:
    import cv2
    return frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
