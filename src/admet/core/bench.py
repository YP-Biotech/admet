"""admet bench: the rig put through its paces, each target a set of checks with a pass or a fail.

camera     the camera alone, one consumer added a stage at a time (see camera.bench)
fluidics   the Fluigent alone, through the protocol engine: a profile of setpoints, then the run's
           timeline read back for gaps, response, accuracy and noise
sync       both at once, as an experiment runs them: a protocol whose every step records, with the
           live QC on; each step's video, frames and telemetry checked
soak       sync set after set, unattended, for a while (15 minutes by default); every check summed over
           the sets, and the program's memory, threads and the disk watched for creeping

Every check says what was measured, the limit it is held to, and whether it passed. Nothing a bench
records stays in the home's data: it runs in a home of its own, with the rig's settings copied in,
and only the report is kept, in the home's bench folder.
"""

from __future__ import annotations

import json
import shutil
import statistics
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

TARGETS = ("camera", "fluidics", "sync", "soak")
POLL_GAP_S = 0.5                  # longest a reading may be missing from the timeline
STEP_TIME_S = 0.25                # how far a step may end from its time stop


@dataclass
class Check:
    target: str
    name: str
    value: str
    limit: str
    passed: bool
    detail: str = ""


@dataclass
class Report:
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    def add(self, *checks: Check) -> None:
        self.checks.extend(checks)

    def lines(self) -> list[str]:
        out = [*self.notes, ""] if self.notes else []
        width = max((len(f"{c.target} · {c.name}") for c in self.checks), default=10)
        for c in self.checks:
            out.append(f"{'PASS' if c.passed else 'FAIL'}  {f'{c.target} · {c.name}':<{width}}  {c.value:>14}  "
                       f"limit {c.limit}" + (f"   {c.detail}" if c.detail else ""))
        failed = sum(1 for c in self.checks if not c.passed)
        out += ["", f"{len(self.checks) - failed} of {len(self.checks)} checks passed"
                    + ("" if not failed else f"; {failed} failed")]
        return out

    def as_dict(self) -> dict[str, Any]:
        return {"started_at": self.started_at, "passed": self.passed, "notes": self.notes,
                "checks": [asdict(c) for c in self.checks]}

    def save(self, folder: str | Path) -> Path:
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.started_at.replace(':', '').replace('-', '')}.json"
        path.write_text(json.dumps(self.as_dict(), indent=1) + "\n", encoding="utf-8")
        return path


# -- camera --------------------------------------------------------------------------------------
def camera_checks(results: list[Any], system: Any) -> list[Check]:
    """The camera bench's stages and the system check as checks."""
    checks = []
    for r in results:
        checks.append(Check("camera", f"{r.stage}: frames lost", f"{r.lost} of {r.made}", "0", r.lost == 0,
                            f"{r.camera_fps:.0f} fps, {r.seconds:.0f} s"))
        if r.budget_us:
            checks.append(Check("camera", f"{r.stage}: hand-over p99", f"{r.grab_us_p99:.0f} µs",
                                f"< {r.budget_us * 4:.0f} µs (4 frames)", r.grab_us_p99 < r.budget_us * 4))
    if system is not None and system.disk_mb_s:
        checks.append(Check("camera", "disk speed", f"{system.disk_mb_s:.0f} MB/s", f"≥ {system.needed_mb_s:.0f} MB/s",
                            system.disk_mb_s >= system.needed_mb_s))
    return checks


# -- fluidics ------------------------------------------------------------------------------------
@dataclass
class FluidicsProfile:
    mode: str = "pressure"                       # pressure needs no liquid; flow needs liquid moving
    levels: tuple[float, ...] = (50.0, 100.0, 50.0)
    step_s: float = 6.0
    channels: tuple[int, ...] = (0, 1, 2)

    def document(self) -> dict[str, Any]:
        key = "pressure_setpoints" if self.mode == "pressure" else "sensor_setpoints"
        steps = [{"name": f"level {i + 1}: {level:g}", key: {str(c): level for c in self.channels},
                  "trigger_type": "time", "trigger_params": {"duration_s": self.step_s},
                  "timeout_s": self.step_s + 30, "on_complete": "hold"} for i, level in enumerate(self.levels)]
        steps[-1]["on_complete"] = "zero"
        return {"name": "bench_fluidics", "steps": steps}

    @property
    def unit(self) -> str:
        return "mbar" if self.mode == "pressure" else "µL/min"

    def tolerance(self, setpoint: float) -> float:
        """How close a reading must come to count as at its setpoint."""
        return max(0.05 * abs(setpoint), 3.0 if self.mode == "pressure" else 1.0)

    @property
    def settle_limit_s(self) -> float:
        return 3.0 if self.mode == "pressure" else 10.0


def bench_home(home: Any, parent: str | Path | None = None) -> Path:
    """A home of the bench's own, with the rig's settings: nothing it records lands in the real data.
    Under PARENT when given, so its recordings go to the disk recordings go to."""
    from admet.core.home import AdmetHome

    root = Path(tempfile.mkdtemp(prefix="admet_bench_", dir=parent))
    bench = AdmetHome(root).ensure()
    if Path(home.rig_path).is_file():
        shutil.copy2(home.rig_path, bench.rig_path)
    return root


def _seconds(stamp: str) -> float:
    clock = str(stamp).split("T")[-1][:15]
    h, m, s = clock.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s.split("+")[0])


def run_fluidics(service: Any, profile: FluidicsProfile, *, simulated: bool) -> tuple[list[Check], str]:
    """The profile run through the protocol engine; the checks read off its record and timeline."""
    from admet.core import rundb

    service.do("connect_fluidics", {"simulated": simulated})
    try:
        service.do("apply_corrections")
        plan = service.plan_protocol("run_json_protocol", {"protocol": profile.document()},
                                     run={"name": "bench fluidics"})
        if plan.get("unmet_guards"):
            raise RuntimeError(f"cannot start: {', '.join(plan['unmet_guards'])}")
        service.execute_protocol_plan(plan["plan_id"])
        outcome = service.wait_for_protocol(timeout_s=len(profile.levels) * (profile.step_s + 30) + 30)
        done = service.planned_protocols(plan["plan_id"])["plans"][0]
    finally:
        try:
            service.do("disconnect_fluidics")
        except Exception:
            pass
    run = service.runs.open(done["run_id"])
    return fluidics_checks(run.read(), rundb.timeline_rows(run.ref), profile, outcome), done["run_id"]


def fluidics_checks(record: dict[str, Any], rows: list[dict[str, str]], profile: FluidicsProfile,
                    outcome: str = "completed") -> list[Check]:
    """What the run's record and timeline say about the fluidics."""
    kind = "pressure" if profile.mode == "pressure" else "flow"
    unit = profile.unit
    checks = [Check("fluidics", "protocol ran to the end", record.get("state", outcome), "completed",
                    record.get("state") == "completed")]
    readings = [r for r in rows if r.get(f"{kind}_{profile.channels[0]}_{'mbar' if kind == 'pressure' else 'ul_min'}")]
    times = [_seconds(r["timestamp"]) for r in readings]
    events = record.get("events") or []
    starts = {e["step_index"]: _seconds(e["at"]) for e in events
              if e.get("outcome") == "running" and e.get("step_index", -1) >= 0 and not e.get("confirmation_message")}
    ends = {e["step_index"]: _seconds(e["at"]) for e in events if e.get("outcome") in ("completed", "timed_out")}
    if starts and ends:
        first, last = min(starts.values()), max(ends.values())
        inside = [t for t in times if first <= t <= last]
        gaps = [b - a for a, b in zip([first, *inside], [*inside, last])]
        worst = max(gaps) if gaps else float("inf")
        rate = (len(inside) - 1) / (inside[-1] - inside[0]) if len(inside) > 1 and inside[-1] > inside[0] else 0.0
        checks.append(Check("fluidics", "telemetry gaps", f"{worst:.2f} s", f"≤ {POLL_GAP_S} s", worst <= POLL_GAP_S,
                            f"{len(inside)} readings, {rate:.1f} /s"))
    column = (lambda c: f"pressure_{c}_mbar") if kind == "pressure" else (lambda c: f"flow_{c}_ul_min")
    for index, level in enumerate(profile.levels):
        if index not in starts or index not in ends:
            checks.append(Check("fluidics", f"step {index + 1}", "no events", "started and ended", False))
            continue
        a, b = starts[index], ends[index]
        length = b - a
        checks.append(Check("fluidics", f"step {index + 1}: length", f"{length:.2f} s",
                            f"{profile.step_s:g} ± {STEP_TIME_S} s", abs(length - profile.step_s) <= STEP_TIME_S))
        window = [(t, r) for t, r in zip(times, readings) if a <= t <= b]
        values = {c: [(t, float(r[column(c)])) for t, r in window if r.get(column(c))] for c in profile.channels}
        tol = profile.tolerance(level)
        settle = []
        for c, series in values.items():
            at = next((t - a for i, (t, v) in enumerate(series)
                       if all(abs(v2 - level) <= tol for t2, v2 in series[i:] if t2 - t <= 1.0)), None)
            settle.append(at)
        worst_settle = max((s for s in settle if s is not None), default=None)
        all_settled = all(s is not None for s in settle)
        checks.append(Check("fluidics", f"step {index + 1}: settles", "never" if not all_settled else f"{worst_settle:.1f} s",
                            f"≤ {profile.settle_limit_s:g} s", all_settled and worst_settle <= profile.settle_limit_s,
                            f"to {level:g} {unit} ± {tol:g}"))
        late = {c: [v for t, v in series if t >= a + length / 2] for c, series in values.items()}
        means = {c: statistics.fmean(v) for c, v in late.items() if len(v) >= 3}
        if means:
            error = max(abs(m - level) for m in means.values())
            checks.append(Check("fluidics", f"step {index + 1}: accuracy", f"{error:.1f} {unit}", f"≤ {tol:g} {unit}",
                                error <= tol, "worst channel, second half of the step"))
            noise = max(statistics.pstdev(v) for v in late.values() if len(v) >= 3)
            limit = max(0.02 * abs(level), 1.0 if kind == "pressure" else 0.5)
            checks.append(Check("fluidics", f"step {index + 1}: steadiness", f"±{noise:.1f} {unit}", f"≤ ±{limit:g} {unit}",
                                noise <= limit, "standard deviation, worst channel"))
    return checks


# -- sync and soak -------------------------------------------------------------------------------
FRAME_LOSS = 0.005                # how far below the camera's rate a recording may deliver
QC_EVERY_S = 2.0                  # a live QC row at least this often while recording


@dataclass
class SyncProfile:
    steps: int = 3
    step_s: float = 20.0
    levels: tuple[float, ...] = (50.0, 100.0, 50.0)     # pressure, mbar, cycled over the steps
    channels: tuple[int, ...] = (0, 1, 2)

    def document(self) -> dict[str, Any]:
        steps = []
        for i in range(self.steps):
            level = self.levels[i % len(self.levels)]
            steps.append({"name": f"step {i + 1}: {level:g} mbar", "pressure_setpoints": {str(c): level for c in self.channels},
                          "trigger_type": "time", "trigger_params": {"duration_s": self.step_s},
                          "timeout_s": self.step_s + 60, "on_complete": "hold", "record": True,
                          "record_max_s": min(self.step_s, 100.0)})
        steps[-1]["on_complete"] = "zero"
        return {"name": "bench_sync", "steps": steps}


def connect_rig(service: Any, *, simulated: bool, camera_settings: dict[str, Any], model_fps: float = 0.0) -> float:
    """Camera and Fluigent connected, corrections applied, the camera live; the camera's frame rate.
    Refused at once when the video encoder is missing: every recording would wait to be encoded."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg, the video encoder, is not on this computer's PATH: recordings cannot be encoded")
    if model_fps:
        from admet.engines.acquisition.camera.camera import Camera
        from admet.engines.acquisition.camera.model import ModelCamera
        from admet.engines.acquisition.camera.model_pylon import model_pylon

        service.engine("acquisition").camera = Camera(pylon_module=model_pylon(ModelCamera(model_fps, 320, 60)))
    connected = service.run("acquisition", "connect_camera", {"camera_index": 0, **camera_settings}).metadata
    if not connected.get("camera_connect_ok"):
        raise RuntimeError(f"the camera did not connect: {connected.get('camera_connect_message') or connected}")
    service.run("acquisition", "start_camera_live", {})
    service.do("connect_fluidics", {"simulated": simulated})
    service.do("apply_corrections")
    camera = service.engine("acquisition").camera
    fps = float(camera.get_parameter("ResultingFrameRate", value_only=True).get("value") or model_fps or 0.0)
    return fps


def disconnect_rig(service: Any) -> None:
    for action in ("stop_camera_live", "disconnect_camera"):
        try:
            service.run("acquisition", action, {})
        except Exception:
            pass
    try:
        service.do("disconnect_fluidics")
    except Exception:
        pass


def run_set(service: Any, profile: SyncProfile, *, settle_s: float | None = None) -> tuple[dict[str, Any], list[dict[str, str]], Path]:
    """One set: the profile run, its videos encoded; its record, timeline and folder. The wait for the
    encodes ends at the first that failed, or after SETTLE_S (twice the recorded time, a minute at least)."""
    import time

    from admet.core import rundb
    from admet.engines.acquisition.camera.video import wait_for_writers

    plan = service.plan_protocol("run_json_protocol", {"protocol": profile.document()}, run={"name": "bench sync"})
    if plan.get("unmet_guards"):
        raise RuntimeError(f"cannot start: {', '.join(plan['unmet_guards'])}")
    service.execute_protocol_plan(plan["plan_id"])
    service.wait_for_protocol(timeout_s=profile.steps * (profile.step_s + 60) + 60)
    run_id = service.planned_protocols(plan["plan_id"])["plans"][0]["run_id"]
    run = service.runs.open(run_id)
    settle_s = settle_s if settle_s is not None else max(60.0, 2 * profile.steps * profile.step_s)
    wait_for_writers(settle_s)
    deadline = time.monotonic() + settle_s
    record = run.read()
    while time.monotonic() < deadline:
        videos = (record.get("artifacts") or {}).get("videos") or []
        if len(videos) >= profile.steps and all(v.get("encoded") is not None for v in videos) \
                or any(v.get("encoded") is False for v in videos):
            break
        time.sleep(0.5)
        record = run.read()
    return record, rundb.timeline_rows(run.ref), run.path


def _video_frames(path: Path) -> int | None:
    try:
        import cv2
    except ImportError:
        return None
    capture = cv2.VideoCapture(str(path))
    try:
        return int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) if capture.isOpened() else None
    finally:
        capture.release()


def sync_checks(record: dict[str, Any], rows: list[dict[str, str]], folder: Path, profile: SyncProfile,
                camera_fps: float) -> list[Check]:
    """Each step's recording against the camera, its video on the disk, and the telemetry around it."""
    checks = [Check("sync", "protocol ran to the end", record.get("state", "?"), "completed",
                    record.get("state") == "completed")]
    readings = [r for r in rows if r.get(f"pressure_{profile.channels[0]}_mbar")]
    times = [_seconds(r["timestamp"]) for r in readings]
    events = record.get("events") or []
    starts = {e["step_index"]: _seconds(e["at"]) for e in events
              if e.get("outcome") == "running" and e.get("step_index", -1) >= 0 and not e.get("confirmation_message")}
    ends = {e["step_index"]: _seconds(e["at"]) for e in events if e.get("outcome") in ("completed", "timed_out")}
    if starts and ends:
        first, last = min(starts.values()), max(ends.values())
        inside = [t for t in times if first <= t <= last]
        worst = max((b - a for a, b in zip([first, *inside], [*inside, last])), default=float("inf"))
        checks.append(Check("sync", "telemetry gaps", f"{worst:.2f} s", f"≤ {POLL_GAP_S} s", worst <= POLL_GAP_S,
                            f"{len(inside)} readings while the camera recorded"))
    videos = {v.get("step"): v for v in (record.get("artifacts") or {}).get("videos") or []}
    for index in range(profile.steps):
        step = index + 1
        if index in starts and index in ends:
            length = ends[index] - starts[index]
            checks.append(Check("sync", f"step {step}: length", f"{length:.2f} s", f"{profile.step_s:g} ± {STEP_TIME_S} s",
                                abs(length - profile.step_s) <= STEP_TIME_S))
        video = videos.get(step)
        if not video:
            checks.append(Check("sync", f"step {step}: recording", "none", "one per step", False))
            continue
        fps = float(video.get("acquisition_fps") or 0.0)
        short = 1 - fps / camera_fps if camera_fps else 1.0
        checks.append(Check("sync", f"step {step}: frames delivered", f"{fps:.0f} fps", f"≥ {camera_fps * (1 - FRAME_LOSS):.0f} fps",
                            short <= FRAME_LOSS, f"{video.get('frames_recorded')} frames in {video.get('duration_s')} s"))
        path = Path(folder) / Path(str(video.get("video_path") or "")).name
        on_disk = _video_frames(path) if path.is_file() else None
        recorded = int(video.get("frames_recorded") or 0)
        checks.append(Check("sync", f"step {step}: video on disk", "missing" if not path.is_file() else
                            (f"{on_disk} frames" if on_disk is not None else "present"),
                            f"{recorded} frames", path.is_file() and video.get("encoded") is True
                            and (on_disk is None or on_disk == recorded)))
        qc = [r for r in rows if r.get("recording_id") == video.get("recording_id")]
        enough = max(1, int(float(video.get("duration_s") or 0) / QC_EVERY_S))
        checks.append(Check("sync", f"step {step}: live QC", f"{len(qc)} rows", f"≥ {enough}", len(qc) >= enough))
    sealed = (Path(folder) / "run.db").is_file()
    checks.append(Check("sync", "run sealed into its folder", "yes" if sealed else "no", "yes", sealed))
    return checks


def process_memory_mb() -> float:
    """This program's resident memory, MB (its peak where the system tells no more); 0 when it cannot
    be read."""
    import os
    import sys

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)        # type: ignore[attr-defined]
        # The process handle is 64 bits wide: without its types ctypes passes it as a 32-bit int and the
        # call fails, leaving every counter at 0.
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        if not kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return 0.0
        return counters.WorkingSetSize / 2**20
    statm = Path("/proc/self/statm")
    if statm.is_file():
        return int(statm.read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 2**10


MEMORY_GROWTH_MB = 300.0          # how much the program may grow from the second set to the last
THREAD_GROWTH = 3


def soak_checks(sets: list[list[Check]], samples: list[tuple[float, int, float]], wanted_s: float,
                elapsed_s: float, wanted_sets: int | None = None) -> list[Check]:
    """The sets' checks condensed, one line a check: how many sets failed it and the first that did;
    then the program's memory and threads and the disk across the sets. WANTED_SETS, when given, is
    what the soak was to run instead of a time."""
    if wanted_sets:
        out = [Check("soak", "sets run", f"{len(sets)} in {elapsed_s / 60:.1f} min", f"{wanted_sets} sets",
                     len(sets) >= wanted_sets)]
    else:
        out = [Check("soak", "sets run", f"{len(sets)} in {elapsed_s / 60:.1f} min", f"{wanted_s / 60:g} min",
                     elapsed_s >= wanted_s * 0.95 and bool(sets))]
    names: dict[str, list[tuple[int, Check]]] = {}
    for n, checks in enumerate(sets, 1):
        for check in checks:
            names.setdefault(check.name, []).append((n, check))
    for name, seen in names.items():
        failed = [(n, c) for n, c in seen if not c.passed]
        first = failed[0] if failed else None
        out.append(Check("soak", name, f"{len(seen) - len(failed)}/{len(seen)} sets", "every set", not failed,
                         f"set {first[0]}: {first[1].value}, limit {first[1].limit}" if first else ""))
    if len(samples) >= 3:
        memory = [m for m, _t, _d in samples]
        grew = memory[-1] - memory[1]
        if min(memory) <= 0:
            out.append(Check("soak", "memory growth", "not measured", f"≤ {MEMORY_GROWTH_MB:g} MB", False,
                             "this computer did not tell the program's memory"))
        else:
            out.append(Check("soak", "memory growth", f"{grew:+.0f} MB", f"≤ {MEMORY_GROWTH_MB:g} MB",
                             grew <= MEMORY_GROWTH_MB, f"{memory[1]:.0f} → {memory[-1]:.0f} MB from set 2 to the last"))
        threads = [t for _m, t, _d in samples]
        out.append(Check("soak", "thread growth", f"{threads[-1] - threads[1]:+d}", f"≤ {THREAD_GROWTH}",
                         threads[-1] - threads[1] <= THREAD_GROWTH, f"{threads[1]} → {threads[-1]} threads"))
        disk = [d for _m, _t, d in samples]
        out.append(Check("soak", "disk left", f"{disk[-1]:.1f} GB", "≥ 5 GB", disk[-1] >= 5.0,
                         f"{disk[0] - disk[-1]:.1f} GB used by the sets"))
    return out
