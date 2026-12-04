"""Built-in rig commands for agent jobs: a job is one line, ``RESULT = rig.stepped(steps=[...])``.

Each command takes the job's context (the service, its folder, ``check()``, the liquid budget and
a way to ask the person at the rig) and leaves the rig as it found it: fluidics and camera
disconnected, the chip at rest after a stepped run, every channel at 0 after a wash.
"""

from __future__ import annotations

import contextlib
import functools
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

REST = (37.0, 25.0, 40.0)                 # mbar, oil/M1/M2: the chip at rest
CHANNELS = 3
UI_ONLY = {"camera_index", "camera_nerd_mode", "camera_preview_off_recording", "camera_video_fps"}
MEAN_S = 5.0                              # the stretch of each step its means cover, s
LEAD_S, TAIL_S = 1.0, 3.0                 # recorded before the first step and after rest, s


def _ask(message: str, timeout_s: float | None = None) -> bool:
    input(f"{message} [Enter] ")
    return True


@dataclass
class Context:
    service: Any
    out: Path
    check: Callable[[], None] = lambda: None
    budget: Any = None
    wait_for_user: Callable[..., bool] = _ask


def bind(context: Context) -> SimpleNamespace:
    """The commands with the job's context in hand: what a job sees as ``rig``."""
    service = context.service
    return SimpleNamespace(
        REST=REST, stepped=functools.partial(stepped, context), wash=functools.partial(wash, context),
        setup=functools.partial(setup, context), rest=functools.partial(rest, service),
        rest_check=functools.partial(rest_check, service), corrections=functools.partial(rig_corrections, service),
        readings=functools.partial(readings, service))


# -- the rig's settings ------------------------------------------------------------------------------
def rig_corrections(service: Any, table: str | None = None) -> dict[str, Any]:
    """The settings for apply_corrections, as control applies them: each channel on the profile the
    rig last used, else the channel's default. With TABLE "IPA" every channel reads IPA: the rig's own
    IPA profile for the channel's unit when it has one, else Fluigent's IPA table at scale 1."""
    from admet.engines.acquisition.fluidics.config import FLUIDIC_CHANNEL_UNITS, FLUIDIC_CHANNELS
    from admet.engines.acquisition.fluidics.liquids import channel_profile, default_profiles, parse_profiles

    if table not in (None, "IPA"):
        raise ValueError(f"table is None (the rig's profiles) or 'IPA', not {table!r}")
    rig = service.rig()
    saved = rig.get("calibration") or {}
    own = parse_profiles(rig.get("profiles") or [])
    profiles = {p.id: p for p in (*default_profiles(), *own)}
    settings: dict[str, Any] = {}
    for prefix, _label, calibration, scale, square, cube in FLUIDIC_CHANNELS:
        profile = profiles.get(channel_profile(saved, prefix))
        if table == "IPA":
            ipa = [p for p in own if p.liquid == "ipa" and p.unit == FLUIDIC_CHANNEL_UNITS[prefix]]
            profile = profile if profile in ipa else (ipa[0] if ipa else None)
            calibration, scale, square, cube = "IPA", 1.0, 0.0, 0.0
        settings.update(profile.corrections(prefix) if profile else {
            f"{prefix}_calibration": calibration, f"{prefix}_scale": scale,
            f"{prefix}_offset": square, f"{prefix}_quadratic": cube})
    return settings


def rig_camera(service: Any, **overrides: Any) -> dict[str, Any]:
    """The camera settings the rig keeps (control's camera page) as set_camera_settings takes them."""
    camera = {k: v for k, v in (service.rig().get("camera") or {}).items() if k not in UI_ONLY}
    return camera | overrides


# -- fluidics ----------------------------------------------------------------------------------------
def set_pressures(service: Any, values: tuple[float, ...]) -> None:
    for index, value in enumerate(values):
        service.run("acquisition", "set_channel_pressure", {"channel_index": index, "channel_pressure_mbar": float(value)})


def release_at_zero(service: Any, timeout_s: float = 15.0, limit_mbar: float = 5.0) -> list[float]:
    """Every channel to 0 mbar, waiting until each reads under LIMIT_MBAR before the fluidics are released,
    so no unit is let go still holding pressure; the last pressures read."""
    set_pressures(service, (0.0,) * CHANNELS)
    end = time.monotonic() + timeout_s
    pressures: list[float] = []
    while time.monotonic() < end:
        time.sleep(0.5)
        pressures = readings(service, 0.5)["pressures"]
        if pressures and all(abs(p) < limit_mbar for p in pressures):
            break
    return pressures


def set_flows(service: Any, values: tuple[float, ...]) -> None:
    for index, value in enumerate(values):
        service.run("acquisition", "set_channel_flow", {"channel_index": index, "channel_flow_ul_min": float(value)})


def rest(service: Any, pressures: tuple[float, ...] = REST) -> None:
    """Plain pressure on each channel: the chip at rest."""
    set_pressures(service, pressures)


def readings(service: Any, seconds: float = 1.0) -> dict[str, list[float]]:
    """Each channel's mean pressure (mbar) and flow (µL/min) over the last SECONDS of readings."""
    snaps = service.engine("acquisition").recent_snapshots()
    if not snaps:
        return {"pressures": [], "flows": []}
    snaps = [s for s in snaps if s.elapsed_s >= snaps[-1].elapsed_s - seconds] or snaps[-1:]
    return {kind: [round(sum(getattr(s, kind)[i] for s in snaps) / len(snaps), 1) for i in range(CHANNELS)]
            for kind in ("pressures", "flows")}


def rest_check(service: Any, pressures: tuple[float, ...] = REST, tolerance: float = 5.0) -> dict[str, Any]:
    """The pressures read now against PRESSURES: each within TOLERANCE mbar or not."""
    read = readings(service)["pressures"]
    ok = [abs(a - b) <= tolerance for a, b in zip(read, pressures)]
    return {"pressures": read, "target": list(pressures), "ok": ok, "all_ok": bool(read) and all(ok)}


def _hold(context: Context, seconds: float) -> None:
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        context.check()
        time.sleep(min(0.2, left))
    context.check()


def _quietly(service: Any, action: str) -> None:
    with contextlib.suppress(Exception):
        service.run("acquisition", action, {})


# -- camera ------------------------------------------------------------------------------------------
def _open_camera(service: Any, qc_method: str, camera_size: tuple[int, int] | None, **qc: Any) -> None:
    for action in ("stop_camera_live", "disconnect_camera"):
        _quietly(service, action)
    overrides: dict[str, Any] = {"camera_qc_method": qc_method, **qc}
    if camera_size:
        overrides |= {"camera_width": int(camera_size[0]), "camera_height": int(camera_size[1]),
                      "camera_offset_x": 0, "camera_offset_y": 0}
    service.run("acquisition", "connect_camera", {"camera_index": 0})
    service.run("acquisition", "set_camera_settings", rig_camera(service, **overrides))
    service.run("acquisition", "start_camera_live", {})


def _close_camera(service: Any) -> None:
    for action in ("stop_camera_live", "disconnect_camera"):
        _quietly(service, action)


# -- commands ----------------------------------------------------------------------------------------
def stepped(context: Context, steps: list, *, mode: str = "pressure", hold_s: float = 10.0, record: bool = True,
            qc_method: str = "caps", qc_burst_frames: int = 16, qc_window_s: float = 5.0,
            camera_size: tuple[int, int] | None = (320, 80), rest_pressures: tuple[float, ...] = REST,
            label: str = "stepped", simulated: bool = False) -> dict[str, Any]:
    """Each step's three values (pressures in mbar, or flows in µL/min) held for HOLD_S, in one
    recording with live QC from a second before the first step to a few seconds after rest; the
    chip back at rest whatever happens. Each step's means over its last 5 s, the rest check and
    the recording's facts. Where each step was goes to the job's steps.json (see write_steps)."""
    if mode not in ("pressure", "flow"):
        raise ValueError(f"mode is 'pressure' or 'flow', not {mode!r}")
    steps = [tuple(float(v) for v in step) for step in steps]
    if not steps or any(len(step) != CHANNELS for step in steps):
        raise ValueError("each step has three values: oil, M1, M2")
    service, apply = context.service, set_pressures if mode == "pressure" else set_flows
    unit = "mbar" if mode == "pressure" else "uL/min"
    done: list[dict[str, Any]] = []
    timed: list[dict[str, Any]] = []
    stopped: dict[str, Any] = {}
    fluidics = recording = rested = False
    origin: datetime | None = None
    print(f"stepped: {len(steps)} steps of {hold_s:g} s by {mode} ({unit}), rest at {list(rest_pressures)} mbar")
    try:
        if record:
            _open_camera(service, qc_method, camera_size, camera_qc_burst_frames=int(qc_burst_frames),
                         camera_qc_window_s=float(qc_window_s))
        service.do("connect_fluidics", {"simulated": simulated})
        fluidics = True
        service.do("apply_corrections", rig_corrections(service))
        _hold(context, 1.0)
        if record:
            origin = datetime.now()
            service.run("acquisition", "start_recording", {"recording_label": label, "include_video": True})
            recording = True
            _hold(context, LEAD_S)
        print(f"{'step':>4} {'set':>22} {'pressure mbar':>24} {'flow uL/min':>24}")
        for number, values in enumerate(steps, 1):
            started_at = datetime.now()
            origin = origin or started_at
            timed.append({"name": f"step {number}", "mode": mode, "values": list(values), "started_at": started_at})
            apply(service, values)
            _hold(context, hold_s)
            timed[-1]["ended_at"] = datetime.now()
            means = readings(service, MEAN_S)
            done.append({"step": number, mode: list(values), **means})
            print(f"{number:>4} {_row(values):>22} {_row(means['pressures']):>24} {_row(means['flows']):>24}")
        rest(service, rest_pressures)
        rested = True
        print(f"rest at {list(rest_pressures)} mbar")
        _hold(context, TAIL_S if record else 1.0)
    finally:
        try:
            if fluidics and not rested:
                rest(service, rest_pressures)
                print(f"rest at {list(rest_pressures)} mbar")
        finally:
            try:
                if recording:
                    stopped = service.run("acquisition", "stop_recording", {}).metadata or {}
            finally:
                end = rest_check(service, rest_pressures) if fluidics else {}
                if end:
                    print(f"end: pressures {end['pressures']} vs rest {end['target']}: "
                          f"{'ok' if end['all_ok'] else 'OFF'}")
                if fluidics:
                    service.do("disconnect_fluidics")
                if record:
                    _close_camera(service)
                if timed:
                    write_steps(context.out, timed, origin, label, str(stopped.get("video_path") or ""))
    facts = stopped.get("recording") or {}
    kept = {k: facts.get(k) for k in ("frames_recorded", "acquisition_fps", "duration_s", "stopped_by")}
    if record:
        print("recording:", kept)
    return {"mode": mode, "hold_s": hold_s, "steps": done, "rest": end,
            "recording": kept | {"video": str(stopped.get("video_path") or "")} if record else None}


STEPS_CLOCK = ("started_at/ended_at: the rig computer's wall clock (datetime.now()), the clock the run's timeline "
               "timestamps and the video's first_frame_at are read on; start_s/end_s: seconds from the "
               "start_recording call (from the first step without a recording)")


def write_steps(out: Path, timed: list[dict[str, Any]], origin: datetime | None, label: str, video: str) -> Path:
    """Each step's name, mode, values and its start and end into OUT/steps.json, after the steps an
    earlier stepped call of the job left there. A step cut short ends now."""
    path = out / "steps.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        document = {}
    now = datetime.now()
    origin = origin or now
    for step in timed:
        ended = step.get("ended_at") or now
        document.setdefault("steps", []).append({
            "name": step["name"], "mode": step["mode"], "values": step["values"], "label": label, "video": video,
            "started_at": step["started_at"].isoformat(timespec="milliseconds"),
            "ended_at": ended.isoformat(timespec="milliseconds"),
            "start_s": round((step["started_at"] - origin).total_seconds(), 3),
            "end_s": round((ended - origin).total_seconds(), 3)})
    document["clock"] = STEPS_CLOCK
    path.write_text(json.dumps(document, indent=1), encoding="utf-8")
    return path


def wash(context: Context, *, ipa_flows: tuple[float, ...] = (300, 80, 80), ipa_s: float = 60,
         dry_pressures: tuple[float, ...] = (2000, 2000, 2000), dry_s: float = 120,
         simulated: bool = False) -> dict[str, Any]:
    """IPA through every channel, a pause for the person at the rig to put each channel on an empty
    tube, air to dry them, then every channel at 0 and the fluidics released. The liquid budget
    counts none of it."""
    service = context.service
    phases: list[dict[str, Any]] = []
    paused = context.budget.paused() if context.budget is not None else contextlib.nullcontext()
    with paused:
        service.do("connect_fluidics", {"simulated": simulated})
        try:
            service.do("apply_corrections", rig_corrections(service, table="IPA"))
            print(f"wash: IPA at {list(ipa_flows)} uL/min for {ipa_s:g} s (the budget is paused)")
            set_flows(service, tuple(ipa_flows))
            _hold(context, ipa_s)
            phases.append({"phase": "ipa", **readings(service, MEAN_S)})
            set_flows(service, (0.0,) * CHANNELS)
            print("wash: flows at 0")
            context.wait_for_user("switch every channel to an EMPTY tube, then continue")
            print(f"wash: drying at {list(dry_pressures)} mbar for {dry_s:g} s")
            set_pressures(service, tuple(dry_pressures))
            _hold(context, dry_s)
            phases.append({"phase": "dry", **readings(service, MEAN_S)})
        finally:
            try:
                pressures = release_at_zero(service)
                low = pressures and all(abs(p) < 5.0 for p in pressures)
                print(f"wash: pressures {pressures} mbar" + ("" if low else ", NOT yet at 0"))
            finally:
                service.do("disconnect_fluidics")
                print("wash: fluidics released: off")
    return {"phases": phases, "ipa_flows": list(ipa_flows), "ipa_s": ipa_s,
            "dry_pressures": list(dry_pressures), "dry_s": dry_s}


def setup(context: Context, *, minutes: float = 3, qc_method: str = "caps",
          camera_size: tuple[int, int] | None = (320, 80), rest_pressures: tuple[float, ...] = REST,
          simulated: bool = False) -> dict[str, Any]:
    """The chip at rest and a live window on the rig's screen for MINUTES: the frame, the walls,
    what the QC method finds, droplets per frame and a rough rate. Esc or closing the window ends
    it. The last frame and a burst of 64 consecutive frames are kept."""
    import cv2
    import numpy as np

    from admet.engines.opencv.detection import detect, percentile_background
    from admet.engines.opencv.scale import wall_rows

    service = context.service
    engine = service.engine("acquisition")
    title = "admet setup"
    burst: deque = deque(maxlen=64)
    recent: deque = deque(maxlen=40)
    counts: deque = deque(maxlen=30)
    rates: deque = deque(maxlen=30)
    found: dict[str, Any] = {}
    background = walls = None
    unsubscribe = None
    lock = threading.Lock()

    def take(frame: Any) -> None:
        with lock:
            burst.append(frame)
        engine.acknowledge_camera_frame()

    def latest() -> list:
        with lock:
            return list(burst)

    service.do("connect_fluidics", {"simulated": simulated})
    try:
        service.do("apply_corrections", rig_corrections(service))
        rest(service, rest_pressures)
        _hold(context, 2.0)
        check = rest_check(service, rest_pressures)
        print(f"setup: rest {check['pressures']} vs {check['target']} mbar: {'ok' if check['all_ok'] else 'OFF'}")
        _open_camera(service, qc_method, camera_size)
        unsubscribe = engine.subscribe_camera_frames(take)
        fps = float(engine.camera.get_resulting_framerate() or 0.0)
        print(f"setup: live window on the rig for {minutes:g} min at {fps:.0f} fps; Esc or closing it ends it")
        cv2.namedWindow(title, cv2.WINDOW_AUTOSIZE)
        end, background_at = time.monotonic() + minutes * 60, 0.0
        while (left := end - time.monotonic()) > 0:
            context.check()
            frames = latest()[-2:]
            if not frames:
                if cv2.waitKey(30) == 27:
                    break
                continue
            frame = _gray(frames[-1])
            recent.append(frame)
            if time.monotonic() - background_at >= 1.0 and len(recent) >= 5:
                background, background_at = percentile_background(list(recent)), time.monotonic()
                walls = wall_rows(background)
            if background is not None and background.shape == frame.shape:
                found = detect(frame, background, {"method": qc_method})
                counts.append(len(found["properties"]))
                if len(frames) == 2:
                    before = detect(_gray(frames[0]), background, {"method": qc_method})
                    rate = rate_hz(_positions(before), _positions(found), fps)
                    if rate is not None:
                        rates.append(rate)
            image = _draw(frame, walls, found, [
                f"walls {'ok' if walls else 'NOT found'}" + (f" ({walls[0]:.0f}, {walls[1]:.0f} px)" if walls else ""),
                f"droplets per frame {np.mean(counts):.1f}" if counts else "droplets per frame -",
                f"rate ~{np.median(rates):.0f} Hz" if rates else "rate -",
                f"method {qc_method}   {left:.0f} s left   Esc ends"])
            cv2.imshow(title, image)
            if cv2.waitKey(30) == 27 or cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
                break
        files, kept = [], [_gray(f) for f in latest()]
        if kept:
            cv2.imwrite(str(context.out / "setup_last.png"), kept[-1])
            np.save(context.out / "setup_burst.npy", np.stack(kept))
            files = ["setup_last.png", "setup_burst.npy"]
    finally:
        if unsubscribe is not None:
            unsubscribe()
        with contextlib.suppress(Exception):
            cv2.destroyWindow(title)
            cv2.waitKey(1)
        _close_camera(service)
        service.do("disconnect_fluidics")
    result = {"rest": check, "method": qc_method, "fps": fps, "walls": list(walls) if walls else None,
              "droplets_per_frame": round(float(np.mean(counts)), 2) if counts else None,
              "rate_hz": round(float(np.median(rates)), 1) if rates else None, "files": files}
    print("setup:", result)
    return result


def rate_hz(previous: list[float], current: list[float], fps: float) -> float | None:
    """Droplets per second from one frame's droplet positions to the next's: how far the train
    moved per frame, times the frame rate, over the spacing of the droplets. None when unknown."""
    from admet.engines.opencv.tracking import train_shift

    if fps <= 0 or len(current) < 2 or not previous:
        return None
    shift = train_shift([(x, 0.0) for x in previous], [(x, 0.0) for x in current])
    spacing = float(sorted(b - a for a, b in zip(sorted(current), sorted(current)[1:]))[(len(current) - 1) // 2])
    if shift is None or shift[0] <= 0 or spacing <= 0:
        return None
    return shift[0] * fps / spacing


def _positions(found: dict[str, Any]) -> list[float]:
    return list(found.get("fronts") or [p["centroid_x"] for p in found.get("properties", [])])


def _gray(frame: Any) -> Any:
    import cv2

    return frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def _draw(frame: Any, walls: tuple[float, float] | None, found: dict[str, Any], lines: list[str], zoom: int = 3) -> Any:
    import cv2
    import numpy as np

    height, width = frame.shape
    image = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR), (width * zoom, height * zoom),
                       interpolation=cv2.INTER_NEAREST)
    for row in walls or ():
        y = int(round(row * zoom))
        cv2.line(image, (0, y), (width * zoom, y), (255, 200, 0), 1)
    for p in found.get("properties", []):
        x, y, w, h = (int(p[k] * zoom) for k in ("bbox_x", "bbox_y", "bbox_width", "bbox_height"))
        cv2.rectangle(image, (x, y), (x + w, y + h), (0, 200, 0), 1)
    for front in found.get("fronts") or ():
        x = int(round(front * zoom))
        cv2.line(image, (x, 0), (x, 6 * zoom), (0, 0, 255), 2)
    panel = np.zeros((22 * len(lines) + 8, image.shape[1], 3), np.uint8)
    for i, line in enumerate(lines):
        cv2.putText(panel, line, (8, 22 * (i + 1)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (230, 230, 230), 1, cv2.LINE_AA)
    return np.vstack([image, panel])


def _row(values: Any) -> str:
    return " ".join(f"{float(v):7.1f}" for v in values)
