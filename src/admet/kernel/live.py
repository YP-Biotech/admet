"""What a run shows while it goes: the latest frame, the live QC and the fluidics, sampled by the
kernel for the generation window on the rig's screen (admet.kernel.generation_window); not served over HTTP."""
from __future__ import annotations

import base64
import threading
import time
from collections import deque


def jpeg(image):
    import cv2
    if image is None:
        return None
    ok, encoded = cv2.imencode(".jpg", image)
    return base64.b64encode(encoded).decode("ascii") if ok else None


class LiveRun:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = deque(maxlen=1200)
        self.run_word = None
        self.started = self.last_sample = 0.0
        self.qc = {}
        self.qc_at = None

    @staticmethod
    def activity(agent, engine):
        """Identify generation from the running command or the camera currently writing video."""
        job = agent.current
        word = engine.camera_recording_run()
        if job and job.generating.is_set() and job.runs:
            word = job.runs[0]
        if not word:
            return None, None, ""
        if job and word in job.runs:
            return word, job.name, job.waiting
        return word, word, ""

    def sample(self, word, engine):
        now = time.monotonic()
        with self.lock:
            if word != self.run_word:
                self.rows.clear()
                self.started, self.run_word = now, word
                self.last_sample = 0.0
                self.qc, self.qc_at = {}, None
            if not word or now - self.last_sample < 0.5:
                return
            self.last_sample = now
            elapsed = now - self.started
            snapshots = engine.recent_snapshots(limit=1)
            if snapshots:
                snap = snapshots[-1]
                self.rows.append({"elapsed_s": elapsed,
                                  **{f"pressure_{i}_mbar": v for i, v in enumerate(snap.pressures)},
                                  **{f"flow_{i}_ul_min": v for i, v in enumerate(snap.flows)}})
            qc = engine.camera_qc() or {}
            if qc and qc != self.qc:
                self.qc_at = qc.get("at") or now
                self.rows.append({**qc, "elapsed_s": elapsed, "state": qc.get("state") or "measuring"})
            if not qc:
                self.qc_at = None
            self.qc = qc

    def snapshot(self, agent, plot=False):
        from admet.core.run_report import run_report_image
        engine = agent.service.engine("acquisition")
        word, title, waiting = self.activity(agent, engine)
        with self.lock:
            current = word and self.run_word == word
            qc = dict(self.qc) if current else {}
            rows = list(self.rows) if current and plot else []
            qc_at = self.qc_at if current else None
        now = time.monotonic()
        frame, frame_at = engine.timestamped_preview() if word else (None, None)
        return {"job": title, "run": word,
                "waiting": waiting, "qc": qc,
                "qc_age": now - qc_at if qc_at is not None else None,
                "frame_age": now - frame_at if frame_at else None,
                "frame": jpeg(frame) if frame_at and now - frame_at < 2 else None,
                "plot": jpeg(run_report_image(rows, "Generation timeline")) if rows else None}
