"""Built-in rig commands for agent jobs: a job is one line, ``RESULT = rig.stepped(steps=[...])``
(the registered commands of admet.kernel.commands call these with the command line's arguments).

Each command takes the job's context (the service, its folder, ``check()``, the liquid budget and
a way to ask the person at the rig) and leaves the rig as it found it: fluidics and camera
disconnected, the chip at rest after a stepped run or a session setup, every channel at 0 after
a wash. The session setup keeps on the rig the reference pressures and rest pressures later runs
use, and the liquid budget the kernel counts against.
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

from admet.guards import Guard, GuardTrip, checks_for, gray

REST = (37.0, 25.0, 40.0)                 # mbar, oil/M1/M2: the chip at rest without a session
CHANNELS = 3
NAMES = ("L", "M1", "M2")
BUDGET_NAMES = ("oil", "m1", "m2")        # the liquid budget's channels, as the kernel names them
UI_ONLY = {"camera_index", "camera_nerd_mode", "camera_preview_off_recording", "camera_video_fps"}
MEAN_S = 5.0                              # the stretch of each step its means cover, s
LEAD_S, TAIL_S = 1.0, 3.0                 # recorded before the first step and after rest, s


def _ask(message: str, timeout_s: float | None = None, *, answer: bool = False) -> Any:
    text = input(f"{message} [Enter] ")
    return text.strip() if answer else True


@dataclass
class Context:
    service: Any
    out: Path
    check: Callable[[], None] = lambda: None
    budget: Any = None
    wait_for_user: Callable[..., bool] = _ask
    simulated: bool = False                   # simulated fluidics for every command (admet serve --simulated)
    keep_video: bool = False                  # the job's recordings keep their video after the full analysis


def bind(context: Context) -> SimpleNamespace:
    """The commands with the job's context in hand: what a job sees as ``rig``."""
    service = context.service
    return SimpleNamespace(
        REST=REST, stepped=functools.partial(stepped, context), wash=functools.partial(wash, context),
        view=functools.partial(view, context), session_setup=functools.partial(session_setup, context),
        reference=functools.partial(reference, context), session=functools.partial(session, service),
        rest=functools.partial(rest, service),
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


def _hold(context: Context, seconds: float, guard: Guard | None = None) -> None:
    """SECONDS of waiting, the job's check and GUARD's polled every 0.2 s."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        context.check()
        if guard is not None:
            guard.check()
        time.sleep(min(0.2, left))
    context.check()
    if guard is not None:
        guard.check()


def _simulated(context: Context, simulated: bool | None) -> bool:
    """SIMULATED as given, else the context's."""
    return context.simulated if simulated is None else bool(simulated)


def _quietly(service: Any, action: str) -> None:
    with contextlib.suppress(Exception):
        service.run("acquisition", action, {})


# -- camera ------------------------------------------------------------------------------------------
def _open_camera(service: Any, qc_method: str, camera_size: tuple[int, int] | None,
                 offsets: tuple[int, int] | None = None, **qc: Any) -> None:
    """The camera live on the rig's saved settings: CAMERA_SIZE at the saved offsets, or at OFFSETS."""
    for action in ("stop_camera_live", "disconnect_camera"):
        _quietly(service, action)
    overrides: dict[str, Any] = {"camera_qc_method": qc_method, **qc}
    if camera_size:
        overrides |= {"camera_width": int(camera_size[0]), "camera_height": int(camera_size[1])}
    if offsets is not None:
        overrides |= {"camera_offset_x": int(offsets[0]), "camera_offset_y": int(offsets[1])}
    service.run("acquisition", "connect_camera", {"camera_index": 0})
    service.run("acquisition", "set_camera_settings", rig_camera(service, **overrides))
    service.run("acquisition", "start_camera_live", {})


def _close_camera(service: Any) -> None:
    for action in ("stop_camera_live", "disconnect_camera"):
        _quietly(service, action)


# -- run guards --------------------------------------------------------------------------------------
GUARD_WINDOW_S = 600.0                    # the region window and a guard's question wait this long for the person
WARMUP_S = 15.0                           # at a step's values before it starts again; each part of the drift check
REFERENCE_FLOWS = (300.0, 40.0, 40.0)     # µL/min: setup's reference flows when the session keeps none


class RunStopped(Exception):
    """A guard ended the run with the chip at rest: a stop_at_rest action, or the region window or a
    guard's question went unanswered."""


def drift_ratios(a_session: tuple[float, ...], a_now: list[float], rest_pressures: tuple[float, ...]) -> list[float]:
    """Each channel's (A now − rest) / (A session − rest); 1 where the session's A is at rest."""
    return [round((now - low) / (then - low), 4) if then != low else 1.0
            for then, now, low in zip(a_session, a_now, rest_pressures)]


def drift_steps(steps: list[tuple[float, ...]], ratios: list[float],
                rest_pressures: tuple[float, ...]) -> list[tuple[float, ...]]:
    """Each step's pressure p as rest + ratio·(p − rest), so the session's A becomes A now."""
    return [tuple(round(low + r * (p - low), 1) for p, r, low in zip(step, ratios, rest_pressures)) for step in steps]


def _drift_check(context: Context, steps: list[tuple[float, ...]], rest_pressures: tuple[float, ...],
                 timeout_s: float, guard: Guard) -> tuple[list[tuple[float, ...]], dict[str, Any] | None]:
    """WARMUP_S at the session's reference pressures A, then WARMUP_S at its reference flows by flow;
    the pressures of the last MEAN_S are A now, and the steps are mapped by each channel's drift.
    The worst channel's drift goes through GUARD's ``drift`` check: beyond its limit the chip goes to
    rest and the person at the rig is asked whether to go on."""
    service = context.service
    known = session(service)
    if not known.get("reference_pressures"):
        print("drift check: skipped, the rig has no session")
        return steps, None
    a_session = tuple(float(v) for v in known["reference_pressures"])
    flows = tuple(float(v) for v in (known.get("reference_flows") or REFERENCE_FLOWS))
    print(f"drift check: {WARMUP_S:g} s at the session's A {_row(a_session).strip()} mbar, then {WARMUP_S:g} s at "
          f"{_row(flows).strip()} uL/min by flow")
    started = datetime.now()
    guard.begin("drift", a_session, mode="pressure")
    set_pressures(service, a_session)
    _hold(context, WARMUP_S)
    by_flow = datetime.now()
    guard.begin("drift", flows, mode="flow")
    set_flows(service, flows)
    _hold(context, WARMUP_S)
    a_now = readings(service, MEAN_S)["pressures"]
    if len(a_now) != CHANNELS:
        print("drift check: no pressures read, the steps stay as given")
        return steps, None
    ratios = drift_ratios(a_session, a_now, rest_pressures)
    corrected = drift_steps(steps, ratios, rest_pressures)
    worst = max(abs(r - 1.0) for r in ratios) * 100.0
    record = {"a_session": list(a_session), "a_now": list(a_now), "rest": list(rest_pressures),
              "reference_flows": list(flows), "ratios": ratios, "steps_given": [list(s) for s in steps],
              "steps_corrected": [list(s) for s in corrected], "paused": False,
              "started_at": started.isoformat(timespec="milliseconds"),
              "flows_at": by_flow.isoformat(timespec="milliseconds"),
              "ended_at": datetime.now().isoformat(timespec="milliseconds")}
    print(f"drift check: A now {_row(a_now).strip()} mbar, ratios {ratios}")
    for given, mapped in zip(steps, corrected):
        print(f"  {_row(given)}  ->  {_row(mapped)} mbar")
    tripped = guard.judge("drift", worst, f"the chip drifted {worst:.1f} % from the session")
    if tripped is not None and "stop_at_rest" in tripped["action"]:
        raise RunStopped(f"the chip drifted {worst:.1f} % from the session (limit {guard.limit('drift'):g} %): "
                         "the run ended at rest")
    if tripped is not None and "pause_and_ask" in tripped["action"]:
        record["paused"] = True
        rest(service, rest_pressures)
        print(f"drift check: {worst:.1f} % off (limit {guard.limit('drift'):g} %): the chip at rest, waiting at the rig")
        if not context.wait_for_user(f"the chip drifted {worst:.1f} % from the session: press Enter to go on "
                                     f"with the corrected steps, or cancel the job", timeout_s):
            raise RunStopped(f"the drift of {worst:.1f} % was not confirmed at the rig in time: the run ended at rest")
    return corrected, record


def _session_walls(service: Any, camera_size: tuple[int, int] | None) -> tuple[float, float] | None:
    """The walls the session's optics saved, when they were found on a region of CAMERA_SIZE."""
    optics = session(service).get("optics") or {}
    walls, frame = optics.get("wall_px"), optics.get("frame")
    if not walls or len(walls) != 2 or (frame and camera_size and list(frame) != list(camera_size)):
        return None
    return float(walls[0]), float(walls[1])


def _keep_optics(service: Any, optics: dict[str, Any]) -> None:
    """OPTICS as the latest session's (the rig's are saved by the region window)."""
    latest = session(service)
    if latest.get("id"):
        SessionStore.of(service).update(latest["id"], optics=optics)


# -- commands ----------------------------------------------------------------------------------------
def stepped(context: Context, steps: list, *, mode: str = "pressure", hold_s: float = 10.0, record: bool = True,
            qc_method: str = "caps", qc_burst_frames: int = 16, qc_window_s: float = 5.0,
            camera_size: tuple[int, int] | None = (320, 80), rest_pressures: tuple[float, ...] | None = None,
            label: str = "stepped", guards: bool | dict[str, Any] = True, guard_window_s: float = GUARD_WINDOW_S,
            collect: list[int] | None = None, simulated: bool | None = None) -> dict[str, Any]:
    """Each step's three values (pressures in mbar, or flows in µL/min) held for HOLD_S, in one
    recording with live QC from a second before the first step to a few seconds after rest; the
    chip back at rest whatever happens. A step "A" is the session's reference pressures, and the
    rest is the session's unless given (REST without a session). Each step's means over its last
    5 s, the rest check and the recording's facts. Where each step was goes to the job's steps.json
    (see write_steps).

    COLLECT names the steps (1-based) whose droplets are collected into the CLEAN vessel; every
    other phase (the lead-in, the drift check, warm-ups, the other steps, the rest) is WASTE. The
    console then says the vessel at every phase change, from the step's number alone (a pause or a
    repeated step never shifts it), and a loud line when the vessel must be switched; each step's
    ``collected`` goes to steps.json and the collected steps and time to the result. Without it
    nothing is said.

    GUARDS (on by default; a dict overrides the checks, see guards.checks_for): the run guards'
    worker (Guard) watches the walls, the camera's frame rate, the live QC and the fluidics against
    its check list while the run goes, and a pressure run first checks the chip's drift against the
    session (_drift_check) and maps its steps. A check that pauses the run rests the chip, stops
    the recording's segment and asks at the rig: for the camera, setup's region window (the camera
    reconnected first when it was lost; GUARD_WINDOW_S to accept it, else RunStopped), else Enter;
    then it records a new segment, WARMUP_S at the coming step's values and the interrupted step
    again from its start (repeat_step) or the next one. stop_at_rest ends the run at rest. The
    guards' events go to steps.json and the result (``guard_events``)."""
    if mode not in ("pressure", "flow"):
        raise ValueError(f"mode is 'pressure' or 'flow', not {mode!r}")
    service = context.service
    steps = _expand(service, steps, mode)
    rest_pressures = tuple(rest_pressures) if rest_pressures is not None else session_rest(service)
    apply = set_pressures if mode == "pressure" else set_flows
    unit = "mbar" if mode == "pressure" else "uL/min"
    qc = {"camera_qc_burst_frames": int(qc_burst_frames), "camera_qc_window_s": float(qc_window_s)}
    done: list[dict[str, Any]] = []
    timed: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    stops: list[dict[str, Any]] = []
    pauses: list[dict[str, Any]] = []
    drift: dict[str, Any] | None = None
    guard: Guard | None = None
    if collect is not None:
        collect = sorted({int(n) for n in collect})
        if any(n < 1 or n > len(steps) for n in collect):
            raise ValueError(f"collect names steps 1 to {len(steps)}, not {collect}")
    if guards:
        checks = checks_for(session(service), guards if isinstance(guards, dict) else None)
        guard = Guard(context, checks, mode=mode, record=record, rest_pressures=rest_pressures,
                      session_walls=_session_walls(service, camera_size) if record else None)
    fluidics = rested = False
    origin: datetime | None = None
    vessel: list[str] = []                    # the vessel under the outlet, the last one said
    print(f"stepped: {len(steps)} steps of {hold_s:g} s by {mode} ({unit}), rest at {list(rest_pressures)} mbar"
          + ("" if guards else ", no guards")
          + (f", steps {', '.join(map(str, collect))} collected into the CLEAN vessel" if collect else ""))

    def announce(phase: str, kind: str | None) -> None:
        """PHASE's vessel said when collecting: a loud switch line first when KIND (CLEAN or WASTE)
        is not the vessel under the outlet; None for the end."""
        if collect is None:
            return
        if kind is not None and vessel and kind != vessel[-1]:
            print(f"##### NOW switch to the {kind} vessel #####")
        if kind is not None:
            vessel.append(kind)
        print(f"##### {phase} #####")

    def step_vessel(number: int) -> tuple[str, str]:
        """The line announcing step NUMBER's vessel, and the vessel."""
        if collect is not None and number in collect:
            return f"step {number}: CLEAN vessel (collect)", "CLEAN"
        return f"step {number}: WASTE vessel", "WASTE"

    def start_segment() -> None:
        service.run("acquisition", "start_recording", {"recording_label": label, "include_video": True})
        segments.append({"segment": len(segments) + 1, "started_at": datetime.now().isoformat(timespec="milliseconds"),
                         "video": ""})

    def stop_segment() -> None:
        segments[-1]["ended_at"] = datetime.now().isoformat(timespec="milliseconds")
        stopped = service.run("acquisition", "stop_recording", {}).metadata or {}
        segments[-1]["video"] = str(stopped.get("video_path") or "")
        stops.append(stopped)

    def pause(trip: GuardTrip, number: int) -> None:
        """TRIP's pause: the chip at rest, the segment stopped, the person asked (the region window
        for the camera, reconnected first when it was lost), then the guard and a new segment on again."""
        print(trip.headline)
        note = {"at": datetime.now().isoformat(timespec="milliseconds"), "step": number, "check": trip.field,
                "action": list(trip.actions), "why": trip.headline, "walls_before": trip.event.get("reference"),
                "walls_seen": trip.event.get("walls"), "segment_before": len(segments) or None}
        pauses.append(note)
        guard.pause()
        rest(service, rest_pressures)
        if segments and "ended_at" not in segments[-1]:
            stop_segment()
        if trip.field in ("walls", "scale", "frames"):
            lost = trip.field == "frames"
            print(f"rest at {list(rest_pressures)} mbar; "
                  + ("the camera reconnects" if lost else "the region window opens on the rig"))
            try:
                _camera, optics = _place_camera(context, guard_window_s, guard_window_s, None, again=True,
                                                must_accept=True, ask=not lost)
            except TimeoutError as exc:
                note["ended"] = str(exc)
                raise RunStopped(f"{trip.headline} and {exc}: the run ended at rest") from exc
            if optics:
                _keep_optics(service, optics)
            note["walls_after"] = list(optics["wall_px"]) if optics else None
            _open_camera(service, qc_method, camera_size, **qc)
        else:
            print(f"rest at {list(rest_pressures)} mbar; waiting at the rig")
            if not context.wait_for_user(f"{trip.headline}: press Enter to go on, or cancel the job", guard_window_s):
                note["ended"] = "not confirmed in time"
                raise RunStopped(f"{trip.headline} was not confirmed at the rig in time: the run ended at rest")
        guard.resume()
        if record:
            start_segment()
        note |= {"segment_after": len(segments) or None, "resumed_at": datetime.now().isoformat(timespec="milliseconds")}

    try:
        if record:
            _open_camera(service, qc_method, camera_size, **qc)
        service.do("connect_fluidics", {"simulated": _simulated(context, simulated)})
        fluidics = True
        service.do("apply_corrections", rig_corrections(service))
        if guard is not None:
            guard.start()
        _hold(context, 1.0)
        announce("WASTE vessel under the outlet", "WASTE")
        if record:
            origin = datetime.now()
            start_segment()
            if guard is not None:
                guard.begin("lead")
            _hold(context, LEAD_S)
        if guard is not None and mode == "pressure":
            steps, drift = _drift_check(context, steps, rest_pressures, guard_window_s, guard)
        print(f"{'step':>4} {'set':>22} {'pressure mbar':>24} {'flow uL/min':>24}")
        number, warm = 1, False
        while number <= len(steps):
            values, started = steps[number - 1], False
            try:
                if guard is not None:
                    guard.check()
                if warm:
                    announce("warm-up: WASTE vessel", "WASTE")
                    print(f"warm-up: {WARMUP_S:g} s at step {number}'s values, then the step from its start")
                    guard.begin("warmup", values, number)
                    apply(service, values)
                    _hold(context, WARMUP_S, guard)
                announce(*step_vessel(number))
                started_at = datetime.now()
                origin = origin or started_at
                timed.append({"name": f"step {number}", "mode": mode, "values": list(values), "started_at": started_at,
                              "segment": len(segments) or None}
                             | ({"collected": number in collect} if collect is not None else {}))
                started = True
                if guard is not None:
                    guard.begin("step", values, number)
                apply(service, values)
                _hold(context, hold_s, guard)
            except GuardTrip as trip:
                if started:
                    timed[-1] |= {"ended_at": datetime.now(), "name": f"step {number} (interrupted)",
                                  "interrupted": trip.headline}
                if "stop_at_rest" in trip.actions:
                    print(f"{trip.headline}: the run ends at rest")
                    raise RunStopped(f"{trip.headline}: the run ended at rest") from trip
                pause(trip, number)
                warm = True
                if started and "repeat_step" not in trip.actions:
                    number += 1
                continue
            timed[-1]["ended_at"] = datetime.now()
            means = readings(service, MEAN_S)
            done.append({"step": number, mode: list(values), **means})
            print(f"{number:>4} {_row(values):>22} {_row(means['pressures']):>24} {_row(means['flows']):>24}")
            number, warm = number + 1, False
        if guard is not None:
            guard.begin("rest", rest_pressures, mode="pressure")
        rest(service, rest_pressures)
        rested = True
        print(f"rest at {list(rest_pressures)} mbar")
        announce("done: remove the vessel", None)
        _hold(context, TAIL_S if record else 1.0)
        if guard is not None:                     # the rest check: held until the pressures are there, or it warns
            end = time.monotonic() + guard.hold("rest")
            while not guard.settled("rest") and time.monotonic() < end:
                _hold(context, 0.25)
    finally:
        try:
            if guard is not None:
                guard.close()
            if fluidics and not rested:
                rest(service, rest_pressures)
                print(f"rest at {list(rest_pressures)} mbar")
        finally:
            try:
                if segments and "ended_at" not in segments[-1]:
                    stop_segment()
            finally:
                end = rest_check(service, rest_pressures) if fluidics else {}
                if end:
                    print(f"end: pressures {end['pressures']} vs rest {end['target']}: "
                          f"{'ok' if end['all_ok'] else 'OFF'}")
                if fluidics:
                    service.do("disconnect_fluidics")
                if record:
                    _close_camera(service)
                events = guard.events if guard is not None else []
                if timed or pauses or drift or events:
                    write_steps(context.out, timed, origin, label, segments[-1]["video"] if segments else "",
                                segments=segments, pauses=pauses, drift=drift, guard_events=events)
    keys = ("frames_recorded", "acquisition_fps", "duration_s", "stopped_by")
    kept = [{k: (stopped.get("recording") or {}).get(k) for k in keys} | {"video": str(stopped.get("video_path") or "")}
            for stopped in stops]
    if record:
        print("recording:", {k: v for k, v in kept[-1].items() if k != "video"} if len(kept) == 1 else kept)
    result = {"mode": mode, "hold_s": hold_s, "steps": done, "rest": end,
              "recording": kept[-1] | ({"segments": kept} if len(kept) > 1 else {}) if record else None}
    if guard is not None:
        result |= {"drift": drift, "pauses": pauses, "guard_events": guard.events}
    if collect is not None:
        collected = [t for t in timed if t.get("collected") and "ended_at" in t]
        result |= {"collected_steps": collect,
                   "collected_s": round(sum((t["ended_at"] - t["started_at"]).total_seconds() for t in collected), 2)}
    return result


STEPS_CLOCK = ("started_at/ended_at: the rig computer's wall clock (datetime.now()), the clock the run's timeline "
               "timestamps and the video's first_frame_at are read on; start_s/end_s: seconds from the "
               "start_recording call (from the first step without a recording)")


def write_steps(out: Path, timed: list[dict[str, Any]], origin: datetime | None, label: str, video: str, *,
                segments: list[dict[str, Any]] | None = None, pauses: list[dict[str, Any]] | None = None,
                drift: dict[str, Any] | None = None, guard_events: list[dict[str, Any]] | None = None) -> Path:
    """Each step's name, mode, values and its start and end into OUT/steps.json, after the steps an
    earlier stepped call of the job left there. A step cut short ends now. A step recorded in one of
    several SEGMENTS (the recording stopped and started again) names its segment and that one's
    video; the PAUSES between them, the DRIFT check and the GUARD_EVENTS are kept beside the steps."""
    path = out / "steps.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        document = {}
    now = datetime.now()
    origin = origin or now
    videos = {segment["segment"]: segment.get("video") or "" for segment in segments or []}
    several = len(videos) > 1
    for step in timed:
        ended = step.get("ended_at") or now
        entry = {"name": step["name"], "mode": step["mode"], "values": step["values"], "label": label,
                 "video": videos.get(step.get("segment"), video) if several else video,
                 "started_at": step["started_at"].isoformat(timespec="milliseconds"),
                 "ended_at": ended.isoformat(timespec="milliseconds"),
                 "start_s": round((step["started_at"] - origin).total_seconds(), 3),
                 "end_s": round((ended - origin).total_seconds(), 3)}
        if several:
            entry["segment"] = step.get("segment")
        if step.get("interrupted"):
            entry["interrupted"] = step["interrupted"]
        if "collected" in step:
            entry["collected"] = bool(step["collected"])
        document.setdefault("steps", []).append(entry)
    if several:
        document.setdefault("segments", []).extend({"label": label, **segment} for segment in segments)
    if pauses:
        document.setdefault("pauses", []).extend({"label": label, **pause} for pause in pauses)
    if drift:
        document.setdefault("drift", []).append({"label": label, **drift})
    if guard_events:
        document.setdefault("guard_events", []).extend({"label": label, **event} for event in guard_events)
    document["clock"] = STEPS_CLOCK
    path.write_text(json.dumps(document, indent=1), encoding="utf-8")
    return path


def wash(context: Context, *, ipa_flows: tuple[float, ...] = (300, 80, 80), ipa_s: float = 60,
         dry_pressures: tuple[float, ...] = (2000, 2000, 2000), dry_s: float = 120,
         simulated: bool | None = None) -> dict[str, Any]:
    """IPA through every channel, a pause for the person at the rig to put each channel on an empty
    tube, air to dry them, then every channel at 0 and the fluidics released. The liquid budget
    counts none of it."""
    from admet.engines.acquisition.fluidics.config import FLUIDIC_CHANNEL_UNITS

    service = context.service
    phases: list[dict[str, Any]] = []
    paused = context.budget.paused() if context.budget is not None else contextlib.nullcontext()
    simulated = _simulated(context, simulated)
    ipa = rig_corrections(service, table="IPA")
    if simulated:                         # the simulated M units have no IPA table: they stay on water
        ipa |= {f"{prefix}_calibration": "H2O" for prefix, unit in FLUIDIC_CHANNEL_UNITS.items() if unit == "M"}
    with paused:
        service.do("connect_fluidics", {"simulated": simulated})
        try:
            service.do("apply_corrections", ipa)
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


def view(context: Context, *, minutes: float = 3, qc_method: str = "caps",
         camera_size: tuple[int, int] | None = (320, 80), rest_pressures: tuple[float, ...] | None = None,
         simulated: bool | None = None) -> dict[str, Any]:
    """The chip at rest and a live window on the rig's screen for MINUTES: the frame, the walls,
    what the QC method finds, droplets per frame and a rough rate. Esc or closing the window ends
    it. The last frame and a burst of 64 consecutive frames are kept."""
    import cv2
    import numpy as np

    from admet.engines.opencv.detection import detect, percentile_background
    from admet.engines.opencv.scale import wall_rows

    service = context.service
    rest_pressures = tuple(rest_pressures) if rest_pressures is not None else session_rest(service)
    engine = service.engine("acquisition")
    title = "admet view"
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

    service.do("connect_fluidics", {"simulated": _simulated(context, simulated)})
    try:
        service.do("apply_corrections", rig_corrections(service))
        rest(service, rest_pressures)
        _hold(context, 2.0)
        check = rest_check(service, rest_pressures)
        print(f"view: rest {check['pressures']} vs {check['target']} mbar: {'ok' if check['all_ok'] else 'OFF'}")
        _open_camera(service, qc_method, camera_size)
        unsubscribe = engine.subscribe_camera_frames(take)
        fps = float(engine.camera.get_resulting_framerate() or 0.0)
        print(f"view: live window on the rig for {minutes:g} min at {fps:.0f} fps; Esc or closing it ends it")
        cv2.namedWindow(title, cv2.WINDOW_AUTOSIZE)
        end, background_at = time.monotonic() + minutes * 60, 0.0
        while (left := end - time.monotonic()) > 0:
            context.check()
            frames = latest()[-2:]
            if not frames:
                if cv2.waitKey(30) == 27:
                    break
                continue
            frame = gray(frames[-1])
            recent.append(frame)
            if time.monotonic() - background_at >= 1.0 and len(recent) >= 5:
                background, background_at = percentile_background(list(recent)), time.monotonic()
                walls = wall_rows(background)
            if background is not None and background.shape == frame.shape:
                found = detect(frame, background, {"method": qc_method})
                counts.append(len(found["properties"]))
                if len(frames) == 2:
                    before = detect(gray(frames[0]), background, {"method": qc_method})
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
        files, kept = [], [gray(f) for f in latest()]
        if kept:
            cv2.imwrite(str(context.out / "view_last.png"), kept[-1])
            np.save(context.out / "view_burst.npy", np.stack(kept))
            files = ["view_last.png", "view_burst.npy"]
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
    print("view:", result)
    return result


# -- the session ---------------------------------------------------------------------------------
SENSOR = (640, 480)                       # the camera's full sensor, px
ROI = (320, 80)                           # the region runs record, px
SENSOR_ZOOM, ROI_ZOOM = 1.5, 3            # how much bigger the windows show them
CHANNEL_UM = 125.0                        # the channel's width when the rig's optics give none
WALL_MARGIN_PX = 4                        # each wall at least this far inside the region
CALM_FLOW, CALM_S = 1.0, 3.0              # zero flow is settled once every |flow| < 1 µL/min for 3 s
ARROWS = {2424832: (-1, 0), 65361: (-1, 0), 63234: (-1, 0), 2490368: (0, -1), 65362: (0, -1), 63232: (0, -1),
          2555904: (1, 0), 65363: (1, 0), 63235: (1, 0), 2621440: (0, 1), 65364: (0, 1), 63233: (0, 1)}


class SessionStore:
    """Every session setup, done or not, as a row of agent.db in the home's control folder."""

    COLUMNS = ("started_at", "finished_at", "job_id", "state", "reference_flows", "reference_pressures",
               "rest_measured", "rest_final", "prime1", "prime2", "camera", "optics", "notes", "details")
    JSON = {"reference_flows", "reference_pressures", "rest_measured", "rest_final", "prime1", "prime2", "camera",
            "optics", "details"}

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @classmethod
    def of(cls, service: Any) -> SessionStore:
        return cls(Path(service.home.control_dir) / "agent.db")

    @contextlib.contextmanager
    def _connect(self) -> Any:
        import sqlite3

        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.execute("CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, "
                                   + ", ".join(f"{c} TEXT" for c in self.COLUMNS) + ")")
                yield connection
        finally:
            connection.close()

    def add(self, **row: Any) -> int:
        values = [json.dumps(row.get(c)) if c in self.JSON else row.get(c) for c in self.COLUMNS]
        with self._connect() as connection:
            cursor = connection.execute(f"INSERT INTO sessions ({', '.join(self.COLUMNS)}) "
                                        f"VALUES ({', '.join('?' * len(self.COLUMNS))})", values)
            return int(cursor.lastrowid)

    def update(self, row_id: int, **fields: Any) -> None:
        """The session ROW_ID's FIELDS replaced."""
        names = [name for name in fields if name in self.COLUMNS]
        values = [json.dumps(fields[c]) if c in self.JSON else fields[c] for c in names]
        with self._connect() as connection:
            connection.execute(f"UPDATE sessions SET {', '.join(f'{c} = ?' for c in names)} WHERE id = ?",
                               [*values, int(row_id)])

    def list(self, limit: int = 20, *, done_only: bool = False) -> list[dict[str, Any]]:
        """The newest sessions first."""
        where = "WHERE state = 'done' " if done_only else ""
        with self._connect() as connection:
            rows = connection.execute(f"SELECT * FROM sessions {where}ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [{k: json.loads(row[k]) if k in self.JSON and row[k] is not None else row[k] for k in row.keys()}
                for row in rows]

    def latest(self, done_only: bool = True) -> dict[str, Any] | None:
        found = self.list(1, done_only=done_only)
        return found[0] if found else None


def session(service: Any) -> dict[str, Any]:
    """The rig's latest finished session setup: its reference and rest pressures, priming, camera and optics."""
    return SessionStore.of(service).latest() or {}


def session_rest(service: Any) -> tuple[float, ...]:
    """The session's final rest pressures, else REST."""
    final = session(service).get("rest_final")
    return tuple(float(v) for v in final) if final else REST


def session_reference(service: Any) -> tuple[float, ...]:
    """The session's reference pressures, mbar oil/M1/M2."""
    pressures = session(service).get("reference_pressures")
    if not pressures:
        raise ValueError("the rig has no session: run setup first")
    return tuple(float(v) for v in pressures)


def _expand(service: Any, steps: list, mode: str) -> list[tuple[float, ...]]:
    """The steps as three values each, a step "A" as the session's reference pressures."""
    expanded = []
    for step in steps:
        if isinstance(step, str):
            if step.strip().upper() != "A" or mode != "pressure":
                raise ValueError(f"a step given by name is 'A', the session's reference pressures, not {step!r}")
            step = session_reference(service)
        expanded.append(tuple(float(v) for v in step))
    if not expanded or any(len(step) != CHANNELS for step in expanded):
        raise ValueError("each step has three values: oil, M1, M2")
    return expanded


def reference(context: Context, *, hold_s: float = 30.0, label: str = "reference", **given: Any) -> dict[str, Any]:
    """The session's reference pressures held for HOLD_S, recorded as a stepped run is."""
    return stepped(context, ["A"], mode="pressure", hold_s=hold_s, label=label, **given)


def session_setup(context: Context, *, position_min: float = 10.0, roi_min: float = 10.0,
                  prime_flows: tuple[float, ...] = (100, 50, 50), prime_timeout_s: float = 600.0,
                  attach_timeout_s: float = 1800.0, reference_flows: tuple[float, ...] = (300, 40, 40),
                  reference_s: float = 15.0, mean_s: float = 5.0, settle_s: float = 20.0,
                  correct_timeout_s: float = 300.0, channel_width_um: float | None = None, camera: bool = True,
                  camera_check: bool = True, correct: Callable[[list[float], list[float]], Any] | None = None,
                  budget: tuple[float, ...] | None = None, simulated: bool | None = None) -> dict[str, Any]:
    """The session setup at the rig, phase by phase, each step started by the person there:
    the camera placed (full sensor, then the 320×80 region with its walls), each channel primed
    before and after the tubing goes on the chip, the reference flows held to read their pressures,
    zero flow to read the rest pressures, the region checked again (the tubing may have moved the
    chip), the rest pressures corrected by hand beside the liquid in the reservoirs (BUDGET, µL
    oil/M1/M2, prefilled with the kernel's limits when not given), and the chip left at them. The
    session goes to agent.db (a cut-short one too, with its state), setup.json and the result, the
    liquid as ``budget`` in its details; the camera's region and the optics to the rig's settings;
    the kernel's budget is reset to the liquid, its counters started over. On any error or cancel the
    chip ends at zero flow and rest pressures when known, else at 0 mbar; camera and fluidics are
    released. CAMERA False skips the camera, CAMERA_CHECK False only its second check,
    CORRECT(measured, reference) replaces the window: the rest pressures, or a dict with ``rest``
    and ``budget``."""
    service = context.service
    record: dict[str, Any] = {"started_at": datetime.now().isoformat(timespec="seconds"), "phases": []}
    fluidics = done = False
    known: list[float] | None = None
    liquid: list[float] | None = None
    state, notes = "failed", ""

    def phase(number: int, text: str) -> None:
        print(f"===== setup {number}/9: {text} =====")
        record["phases"].append({"phase": number, "what": text, "at": datetime.now().isoformat(timespec="seconds")})

    try:
        phase(1, "fluidics on the rig's calibration, camera")
        service.do("connect_fluidics", {"simulated": _simulated(context, simulated)})
        fluidics = True
        service.do("apply_corrections", rig_corrections(service))
        phase(2, "camera position")
        record["camera"], record["optics"] = (
            _place_camera(context, position_min * 60, roi_min * 60, channel_width_um) if camera else (None, None))
        if not camera:
            print("camera: skipped")
        phase(3, "prime 1: tubing not on the chip, the other channels at 0 mbar")
        record["prime_1"] = _prime(context, prime_flows, "pressure", prime_timeout_s)
        phase(4, "tubing onto the chip")
        if not context.wait_for_user("attach the tubing to the chip, then press Enter", attach_timeout_s):
            raise TimeoutError("the tubing was not attached in time")
        phase(5, "prime 2: on the chip, the other channels held at zero flow")
        record["prime_2"] = _prime(context, prime_flows, "flow", prime_timeout_s)
        phase(6, f"reference {_row(reference_flows).strip()} uL/min by flow for {reference_s:g} s, then zero flow")
        record["reference"], measured = _reference(context, reference_flows, reference_s, mean_s, settle_s)
        measured = _not_below_zero(measured, "measured rest")
        known = measured
        phase(7, "camera check: the region again after the tubing went on")
        if camera and camera_check:
            record["camera_first"], record["optics_first"] = record["camera"], record["optics"]
            record["camera"], optics = _place_camera(context, position_min * 60, roi_min * 60, channel_width_um,
                                                     again=True)
            record["optics"] = optics or record["optics"]
        else:
            print("camera check: skipped")
        phase(8, "rest pressures by hand, the liquid in the reservoirs")
        final, liquid = _correct_rest(context, measured, record["reference"]["pressures"],
                                      _prefilled_budget(context, budget), correct, correct_timeout_s)
        known = final
        set_pressures(service, tuple(final))
        print(f"rest at {_row(final).strip()} mbar")
        _hold(context, 3.0)
        check = rest_check(service, tuple(final))
        print(f"rest check: {check['pressures']} vs {check['target']} mbar: {'ok' if check['all_ok'] else 'OFF'}")
        record["rest"] = {"measured": measured, "final": final, "edited": final != measured, "check": check,
                          "settled": record["reference"].pop("settled")}
        record["budget"] = liquid
        phase(9, "session saved")
        done, state = True, "done"
    except BaseException as exc:
        state = "cancelled" if type(exc).__name__ in ("Cancelled", "KeyboardInterrupt") else "failed"
        notes = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            if fluidics and not done:
                _safe_end(service, known)
        finally:
            try:
                if fluidics:
                    service.do("disconnect_fluidics")
                    print("setup: fluidics released" + ("" if done else " after the setup was cut short"))
            finally:
                record |= {"finished_at": datetime.now().isoformat(timespec="seconds"), "state": state, "notes": notes}
                try:
                    record["id"] = _keep_session(context, record)
                except Exception:
                    if done:
                        raise
                    print("setup: the cut-short session could not be kept")
    if context.budget is not None and liquid is not None:
        context.budget.reset(dict(zip(BUDGET_NAMES, liquid)), f"session {record['id']}")
    print(f"setup: reference {record['reference']['pressures']} mbar, rest {record['rest']['final']} mbar, "
          f"liquid {_row(liquid).strip()} uL (the budget's counters start over)")
    return record


def _prefilled_budget(context: Context, budget: tuple[float, ...] | None) -> list[float]:
    """The liquid the setup's window starts with: BUDGET as given, else the kernel's limits, else the default."""
    if budget is not None:
        values = [float(v) for v in budget]
    elif context.budget is not None:
        values = [float(context.budget.limits.get(name, 0.0)) for name in BUDGET_NAMES]
    else:
        from admet.agent import DEFAULT_BUDGET

        values = [float(DEFAULT_BUDGET[name]) for name in BUDGET_NAMES]
    if len(values) != CHANNELS:
        raise ValueError("the budget is three values, uL: oil, M1, M2")
    return values


def _keep_session(context: Context, record: dict[str, Any]) -> int:
    """The session as a row of agent.db and as the job's setup.json; its row id."""
    reference = record.get("reference") or {}
    rest = record.get("rest") or {}
    row = SessionStore.of(context.service).add(
        started_at=record["started_at"], finished_at=record["finished_at"], job_id=context.out.name,
        state=record["state"], reference_flows=reference.get("flows"), reference_pressures=reference.get("pressures"),
        rest_measured=rest.get("measured"), rest_final=rest.get("final"), prime1=record.get("prime_1"),
        prime2=record.get("prime_2"), camera=record.get("camera"), optics=record.get("optics"),
        notes=record["notes"], details=record)
    (context.out / "setup.json").write_text(json.dumps(record | {"id": row}, indent=1), encoding="utf-8")
    print(f"setup: session {row} kept ({record['state']})")
    return row


def _safe_end(service: Any, rest_pressures: list[float] | None) -> None:
    """Zero flow, then the rest pressures when known, else every channel at 0 mbar."""
    try:
        set_flows(service, (0.0,) * CHANNELS)
    finally:
        if rest_pressures:
            rest(service, tuple(rest_pressures))
            print(f"setup: zero flow, then rest at {_row(rest_pressures).strip()} mbar")
        else:
            print(f"setup: zero flow, then 0 mbar: {release_at_zero(service)}")


def _prime(context: Context, flows: tuple[float, ...], others: str, timeout_s: float) -> list[dict[str, Any]]:
    """Each channel in turn at its flow from Enter to Enter, the others at 0 mbar (OTHERS
    "pressure") or at zero flow ("flow"): its seconds, volume pushed and mean pressure."""
    service, primed = context.service, []
    for index, flow in enumerate(flows):
        name = NAMES[index]
        if not context.wait_for_user(f"press Enter to START priming {name} at {float(flow):g} uL/min", timeout_s):
            raise TimeoutError(f"priming {name} was not started in time")
        for other in range(CHANNELS):
            if other != index:
                _hold_channel(service, other, others)
        _set_flow(service, index, float(flow))
        started = time.monotonic()
        with _Sampler(service) as sampler:
            stopped = context.wait_for_user(f"{name} priming at {float(flow):g} uL/min: press Enter to STOP", timeout_s)
        seconds = time.monotonic() - started
        _hold_channel(service, index, others)
        primed.append({"channel": name, "flow_ul_min": float(flow), "timed_out": not stopped,
                       **sampler.summary(index, seconds)})
        p = primed[-1]
        print(f"prime {name}: {p['seconds']:.1f} s, {p['volume_ul']:.1f} uL, mean {p['mean_pressure_mbar']} mbar, "
              f"mean flow {p['mean_flow_ul_min']} uL/min" + (", stopped by the timeout" if not stopped else ""))
    return primed


def _hold_channel(service: Any, index: int, how: str) -> None:
    if how == "flow":
        _set_flow(service, index, 0.0)
    else:
        service.run("acquisition", "set_channel_pressure", {"channel_index": index, "channel_pressure_mbar": 0.0})


def _set_flow(service: Any, index: int, flow: float) -> None:
    service.run("acquisition", "set_channel_flow", {"channel_index": index, "channel_flow_ul_min": flow})


class _Sampler:
    """The fluidics' readings collected in the background while a wait for the person blocks."""

    def __init__(self, service: Any) -> None:
        self.engine, self.snaps, self._stop = service.engine("acquisition"), [], threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while True:
            last = self.engine.recent_snapshots(1)
            if last and (not self.snaps or last[-1].elapsed_s > self.snaps[-1].elapsed_s):
                self.snaps.append(last[-1])
            if self._stop.wait(0.1):
                return

    def __enter__(self) -> _Sampler:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        self._thread.join()

    def summary(self, index: int, seconds: float) -> dict[str, Any]:
        """Channel INDEX's mean pressure and flow, and its volume: the sensor's, else flow × time."""
        snaps = self.snaps
        pressure = sum(s.pressures[index] for s in snaps) / len(snaps) if snaps else None
        flow = sum(s.flows[index] for s in snaps) / len(snaps) if snaps else None
        volume = snaps[-1].volumes_ul[index] - snaps[0].volumes_ul[index] if len(snaps) > 1 else 0.0
        source = "sensor"
        if volume <= 0 and flow is not None:
            volume, source = flow * seconds / 60.0, "flow x time"
        return {"seconds": round(seconds, 1), "volume_ul": round(volume, 1), "volume_from": source,
                "mean_pressure_mbar": None if pressure is None else round(pressure, 1),
                "mean_flow_ul_min": None if flow is None else round(flow, 1)}


def _stats(service: Any, seconds: float) -> dict[str, list[float]]:
    """Each channel's mean and SD of pressure and flow over the last SECONDS."""
    snaps = service.engine("acquisition").recent_snapshots()
    snaps = [s for s in snaps if s.elapsed_s >= snaps[-1].elapsed_s - seconds] if snaps else []
    result: dict[str, list[float]] = {}
    for kind in ("pressures", "flows"):
        columns = [[getattr(s, kind)[i] for s in snaps] for i in range(CHANNELS)] if snaps else []
        means = [sum(c) / len(c) for c in columns]
        result[kind] = [round(m, 1) for m in means]
        result[f"{kind}_sd"] = [round((sum((v - m) ** 2 for v in c) / len(c)) ** 0.5, 2) for c, m in zip(columns, means)]
    return result


def _reference(context: Context, flows: tuple[float, ...], seconds: float, mean_s: float,
               settle_s: float) -> tuple[dict[str, Any], list[float]]:
    """The reference FLOWS held for SECONDS, its pressures the means of the last MEAN_S; then
    every channel at zero flow until the flows settle (or SETTLE_S), its pressures the rest."""
    service = context.service
    set_flows(service, tuple(flows))
    _hold(context, seconds)
    held = _stats(service, mean_s)
    print(f"reference: pressures {held['pressures']} mbar (SD {held['pressures_sd']}), "
          f"flows {held['flows']} uL/min (SD {held['flows_sd']})")
    set_flows(service, (0.0,) * CHANNELS)
    print(f"zero flow: waiting for |flow| < {CALM_FLOW:g} uL/min for {CALM_S:g} s (at most {settle_s:g} s)")
    end, calm_since, settled = time.monotonic() + settle_s, None, False
    while time.monotonic() < end:
        _hold(context, 0.25)
        read = readings(service, 0.5)["flows"]
        if read and all(abs(f) < CALM_FLOW for f in read):
            calm_since = calm_since or time.monotonic()
            if time.monotonic() - calm_since >= CALM_S:
                settled = True
                break
        else:
            calm_since = None
    measured = readings(service, 1.0)
    print(f"rest (zero flow{'' if settled else ', NOT settled'}): pressures {measured['pressures']} mbar, "
          f"flows {measured['flows']} uL/min")
    return ({"flows": [float(f) for f in flows], "seconds": seconds, "mean_s": mean_s,
             "pressures": held["pressures"], "pressures_sd": held["pressures_sd"], "flows_read": held["flows"],
             "flows_sd": held["flows_sd"], "settled": settled, "zero_flow_flows": measured["flows"]},
            [float(p) for p in measured["pressures"]])


def _correct_rest(context: Context, measured: list[float], reference_pressures: list[float], liquid: list[float],
                  correct: Callable[[list[float], list[float]], Any] | None,
                  timeout_s: float) -> tuple[list[float], list[float]]:
    """The rest pressures and the liquid in the reservoirs as the person at the rig leaves them: a
    window on the rig (the rest to edit beside the reference, LIQUID to edit), or typed in the
    agent's console without one, or CORRECT; the measured rest and LIQUID when cancelled."""
    print(f"rest measured {_row(measured).strip()} mbar; reference {_row(reference_pressures).strip()} mbar; "
          f"liquid in the reservoirs {_row(liquid).strip()} uL")
    if correct is not None:
        answer = correct(list(measured), list(reference_pressures))
    else:
        try:
            answer = _rest_window(measured, reference_pressures, liquid, timeout_s, context.check)
        except _NoWindow as exc:
            print(f"no window on the rig ({exc}): type them in the agent's console")
            answer = {"rest": _rest_typed(context, timeout_s), "budget": _budget_typed(context, liquid, timeout_s)}
    rest_given, liquid_given = (answer.get("rest"), answer.get("budget")) if isinstance(answer, dict) else (answer, None)
    final = [float(v) for v in rest_given] if rest_given else list(measured)
    if len(final) != CHANNELS:
        raise ValueError("the rest pressures are three values: oil, M1, M2")
    final = _not_below_zero(final, "rest")
    print(f"rest pressures {'set by hand' if final != list(measured) else 'as measured'}: {_row(final).strip()} mbar")
    budget = [float(v) for v in liquid_given] if liquid_given else list(liquid)
    if len(budget) != CHANNELS or any(v < 0 for v in budget):
        raise ValueError("the liquid in the reservoirs is three values, uL, none below 0: oil, M1, M2")
    print(f"liquid in the reservoirs {'set by hand' if budget != list(liquid) else 'as prefilled'}: "
          f"{_row(budget).strip()} uL")
    return final, budget


def _not_below_zero(pressures: list[float], what: str) -> list[float]:
    """PRESSURES with none under 0 mbar, the lowest a channel can be set to: a reading at zero flow
    can come out a little below 0 (sensor noise, an outlet below the chip), and setting it would fail."""
    held = [max(0.0, float(p)) for p in pressures]
    if held != [float(p) for p in pressures]:
        print(f"{what} below 0 mbar ({_row(pressures).strip()}): held at {_row(held).strip()} mbar")
    return held


class _NoWindow(Exception):
    pass


REST_WINDOW = r"""
import json, sys, tkinter as tk
names, measured, reference, liquid = json.loads(sys.argv[1])
root = tk.Tk()
root.title("admet session: rest pressures, liquid in the reservoirs")
try:
    root.attributes("-topmost", True)
except Exception:
    pass
for column, text in enumerate(("channel", "rest mbar", "reference mbar", "liquid in the reservoirs, µL")):
    tk.Label(root, text=text, padx=8).grid(row=0, column=column)
fields, liquids = [], []
for i, name in enumerate(names):
    tk.Label(root, text=name).grid(row=i + 1, column=0)
    fields.append(tk.StringVar(value=f"{measured[i]:.1f}"))
    tk.Entry(root, textvariable=fields[-1], width=9).grid(row=i + 1, column=1, padx=8, pady=2)
    tk.Label(root, text=f"{reference[i]:.1f}").grid(row=i + 1, column=2)
    liquids.append(tk.StringVar(value=f"{liquid[i]:g}"))
    tk.Entry(root, textvariable=liquids[-1], width=9).grid(row=i + 1, column=3, padx=8, pady=2)
status = tk.Label(root, text="OK keeps these, Cancel the measured rest and the liquid as shown")
status.grid(row=len(names) + 1, column=0, columnspan=4)
answer = {"values": None, "budget": None}
def ok(*_):
    try:
        values = [float(v.get()) for v in fields]
        budget = [float(v.get()) for v in liquids]
    except ValueError:
        status.config(text="each one a number: mbar, and µL")
        return
    answer.update(values=values, budget=budget)
    root.destroy()
tk.Button(root, text="OK", command=ok, width=8).grid(row=len(names) + 2, column=1, pady=6)
tk.Button(root, text="Cancel", command=root.destroy, width=8).grid(row=len(names) + 2, column=2, pady=6)
root.bind("<Return>", ok)
root.bind("<Escape>", lambda *_: root.destroy())
root.mainloop()
print(json.dumps(answer))
"""


def _rest_window(measured: list[float], reference_pressures: list[float], liquid: list[float], timeout_s: float,
                 check: Callable[[], None]) -> dict[str, list[float] | None] | None:
    """A small window on the rig, in a process of its own (Tk must never live in the agent: torn
    down from another thread it aborts the whole process): the rest pressures to edit, the
    reference ones to read, the LIQUID in the reservoirs to edit. OK gives the edited ones as
    ``rest`` and ``budget``; Cancel, closing it or the timeout None."""
    import json
    import subprocess
    import sys

    try:
        child = subprocess.Popen([sys.executable, "-c", REST_WINDOW,
                                  json.dumps([list(NAMES), list(measured), list(reference_pressures), list(liquid)])],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        raise _NoWindow(str(exc)) from exc
    end = time.monotonic() + timeout_s
    try:
        while child.poll() is None:
            check()
            if time.monotonic() >= end:
                return None
            time.sleep(0.2)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(5)
    out, err = child.communicate()
    if child.returncode != 0:
        raise _NoWindow((err or "").strip().splitlines()[-1] if (err or "").strip() else f"exit {child.returncode}")
    try:
        answer = json.loads(out.strip().splitlines()[-1])
        values, budget = answer["values"], answer.get("budget")
    except (ValueError, IndexError, KeyError, TypeError, AttributeError) as exc:
        raise _NoWindow(f"no answer from the window: {exc}") from exc
    if not values:
        return None
    return {"rest": [float(v) for v in values], "budget": [float(v) for v in budget] if budget else None}


def _rest_typed(context: Context, timeout_s: float) -> list[float] | None:
    """The rest pressures typed in the agent's console as oil,M1,M2; None for a bare Enter."""
    return _typed_triple(context, "rest pressures: type oil,M1,M2 in mbar and press Enter, "
                                  "or just Enter to keep the measured ones", "mbar", timeout_s)


def _budget_typed(context: Context, liquid: list[float], timeout_s: float) -> list[float] | None:
    """The liquid in the reservoirs typed in the agent's console as oil,M1,M2 in µL; None for a bare Enter."""
    return _typed_triple(context, f"liquid in the reservoirs: type oil,M1,M2 in uL and press Enter, "
                                  f"or just Enter to keep {_row(liquid).strip()}", "uL", timeout_s)


def _typed_triple(context: Context, question: str, unit: str, timeout_s: float) -> list[float] | None:
    while True:
        text = context.wait_for_user(question, timeout_s, answer=True)
        if not isinstance(text, str) or not text.strip():
            return None
        try:
            values = [float(v) for v in str(text).replace(";", ",").split(",")]
        except ValueError:
            values = []
        if len(values) == CHANNELS:
            return values
        print(f"{text!r} is not three numbers in {unit}, oil,M1,M2")


def _place_camera(context: Context, sensor_s: float, roi_s: float, channel_width_um: float | None, *,
                  again: bool = False, must_accept: bool = False,
                  ask: bool = True) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The full sensor with the region runs record drawn on it, then that region live with its
    walls, moved with the arrow keys until Enter or Esc. The offsets go to the rig's camera
    settings and the walls' scale to its optics. AGAIN starts at the region and shows the full
    sensor first only when the region shows no walls; with ASK False it keeps the region without
    a window when it shows its walls (the camera lost and found again). MUST_ACCEPT raises
    TimeoutError, nothing saved, when the region window ran out its ROI_S."""
    import cv2

    service = context.service
    engine = service.engine("acquisition")
    saved = dict(service.rig().get("camera") or {})
    x, y = int(saved.get("camera_offset_x") or 0), int(saved.get("camera_offset_y") or 0)
    width_um = float(channel_width_um or (service.rig().get("optics") or {}).get("channel_width_um") or CHANNEL_UM)
    frames: deque = deque(maxlen=2)
    unsubscribe = None
    titles = ("admet setup: camera position", "admet setup: region")

    def take(frame: Any) -> None:
        frames.append(frame)
        engine.acknowledge_camera_frame()

    try:
        _open_camera(service, "caps", ROI if again else SENSOR, (x, y) if again else (0, 0))
        unsubscribe = engine.subscribe_camera_frames(take)
        seen = _walls_seen(context, frames) if again else None
        if again and seen is None:
            print(f"camera: no walls in the region at ({x}, {y}): the full sensor first")
            _move_region(service, 0, 0, SENSOR)
            frames.clear()
            again = False
        if not again:
            print(f"camera: the full sensor with the {ROI[0]}x{ROI[1]} region at ({x}, {y}); Esc or Enter goes on "
                  f"(at most {sensor_s / 60:g} min)")
            _sensor_window(context, titles[0], frames, (x, y), sensor_s)
        if again and not ask:
            walls = seen
            print(f"camera: the region at ({x}, {y}) shows its walls again, {walls[0]:.1f} and {walls[1]:.1f} px")
        else:
            step_x, step_y, top_x, top_y = _offset_limits(engine)
            x, y = min(max(0, x), top_x), min(max(0, y), top_y)
            _move_region(service, x, y)
            frames.clear()
            print(f"camera: the region at ({x}, {y}); arrows move it by {step_x}/{step_y} px, Enter or Esc accepts "
                  f"(at most {roi_s / 60:g} min)")
            opened = time.monotonic()
            x, y, walls = _region_window(context, titles[1], frames, service, (x, y), (step_x, step_y, top_x, top_y),
                                         width_um, roi_s)
            if must_accept and time.monotonic() - opened >= roi_s:
                raise TimeoutError(f"the region window was not accepted within {roi_s / 60:g} min")
    finally:
        if unsubscribe is not None:
            unsubscribe()
        for title in titles:
            with contextlib.suppress(Exception):
                cv2.destroyWindow(title)
        with contextlib.suppress(Exception):
            cv2.waitKey(1)
        _close_camera(service)
    camera = saved | {"camera_offset_x": x, "camera_offset_y": y, "camera_width": ROI[0], "camera_height": ROI[1]}
    service.update_rig(camera=camera)
    optics = None
    if walls:
        optics = {"channel_width_um": width_um, "frame": list(ROI), "measured_at": datetime.now().isoformat(timespec="seconds"),
                  "method": "walls", "microns_per_pixel": round(width_um / (walls[1] - walls[0]), 4),
                  "wall_px": [round(walls[0], 2), round(walls[1], 2)]}
        service.update_rig(optics=optics)
    print(f"camera: region saved at ({x}, {y}); " + (f"{optics['microns_per_pixel']} um/px from walls {optics['wall_px']}"
                                                      if optics else "no walls found: the optics are left as they were"))
    return {"offset_x": x, "offset_y": y, "width": ROI[0], "height": ROI[1]}, optics


def _offset_limits(engine: Any) -> tuple[int, int, int, int]:
    """The camera's offset increments and the largest offsets the region allows."""
    limits = []
    for name, room in (("OffsetX", SENSOR[0] - ROI[0]), ("OffsetY", SENSOR[1] - ROI[1])):
        try:
            found = engine.camera.get_parameter(name)
        except Exception:
            found = {}
        step = found.get("inc")
        limits.append((step if isinstance(step, int) and step > 0 else 16, room))
    return limits[0][0], limits[1][0], limits[0][1], limits[1][1]


def _move_region(service: Any, x: int, y: int, size: tuple[int, int] = ROI) -> None:
    _quietly(service, "stop_camera_live")
    service.run("acquisition", "set_camera_settings", rig_camera(
        service, camera_width=size[0], camera_height=size[1], camera_offset_x=int(x), camera_offset_y=int(y)))
    service.run("acquisition", "start_camera_live", {})


def _walls_seen(context: Context, frames: deque, seconds: float = 3.0) -> tuple[float, float] | None:
    """The walls in up to 20 of the region's frames taken within SECONDS, None when not found."""
    from admet.engines.opencv.detection import percentile_background
    from admet.engines.opencv.scale import wall_rows

    seen: list = []
    end = time.monotonic() + seconds
    while time.monotonic() < end and len(seen) < 20:
        context.check()
        if frames and (not seen or frames[-1] is not seen[-1]):
            seen.append(frames[-1])
        time.sleep(0.02)
    return wall_rows(percentile_background([gray(f) for f in seen])) if len(seen) >= 5 else None


def _sensor_window(context: Context, title: str, frames: deque, at: tuple[int, int], seconds: float) -> None:
    import cv2

    cv2.namedWindow(title, cv2.WINDOW_AUTOSIZE)
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        context.check()
        if frames:
            frame = cv2.cvtColor(gray(frames[-1]), cv2.COLOR_GRAY2BGR)
            cv2.rectangle(frame, at, (at[0] + ROI[0] - 1, at[1] + ROI[1] - 1), (0, 220, 255), 1)
            image = cv2.resize(frame, None, fx=SENSOR_ZOOM, fy=SENSOR_ZOOM, interpolation=cv2.INTER_AREA)
            cv2.putText(image, f"region {ROI[0]}x{ROI[1]} at {at}   {left:.0f} s left   Esc goes on", (8, 22),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 220, 255), 1, cv2.LINE_AA)
            cv2.imshow(title, image)
        if cv2.waitKeyEx(30) in (27, 13, 10) or cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
            break
    with contextlib.suppress(Exception):
        cv2.destroyWindow(title)


def _region_window(context: Context, title: str, frames: deque, service: Any, at: tuple[int, int],
                   limits: tuple[int, int, int, int], width_um: float,
                   seconds: float) -> tuple[int, int, tuple[float, float] | None]:
    import cv2

    from admet.engines.opencv.detection import percentile_background
    from admet.engines.opencv.scale import wall_rows

    (x, y), (step_x, step_y, top_x, top_y) = at, limits
    recent: deque = deque(maxlen=20)
    walls, background_at, seen = None, 0.0, None
    cv2.namedWindow(title, cv2.WINDOW_AUTOSIZE)
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        context.check()
        if frames:
            frame = gray(frames[-1])
            if frames[-1] is not seen:
                seen = frames[-1]
                recent.append(frame)
            if time.monotonic() - background_at >= 1.0 and len(recent) >= 5:
                walls, background_at = wall_rows(percentile_background(list(recent))), time.monotonic()
            cv2.imshow(title, _draw(frame, walls, {}, _wall_lines(walls, frame.shape[0], width_um) + [
                f"offset ({x}, {y})   arrows move it   Enter or Esc accepts   {left:.0f} s left"], ROI_ZOOM))
        key = cv2.waitKeyEx(30)
        if key in (27, 13, 10) or cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
            break
        if key in ARROWS:
            dx, dy = ARROWS[key]
            moved = (min(max(0, x + dx * step_x), top_x), min(max(0, y + dy * step_y), top_y))
            if moved != (x, y):
                x, y = moved
                _move_region(service, x, y)
                frames.clear()
                recent.clear()
                walls, background_at = None, 0.0
                print(f"camera: region at ({x}, {y})")
    return x, y, walls


def _wall_lines(walls: tuple[float, float] | None, height: int, width_um: float) -> list[str]:
    if not walls:
        return ["walls NOT found"]
    spacing = walls[1] - walls[0]
    inside = walls[0] >= WALL_MARGIN_PX and walls[1] <= height - 1 - WALL_MARGIN_PX
    return [f"walls at {walls[0]:.1f} and {walls[1]:.1f} px, {spacing:.1f} px apart",
            f"{width_um / spacing:.3f} um/px ({width_um:g} um channel)   both inside with margin: "
            f"{'yes' if inside else 'NO'}"]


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
