"""Run guards: one worker on the streams a run produces, a list of checks evaluated at one cadence.

A Check is data: the field watched, its reference (the session, the set point or the run's own
first seconds), the condition with its limit, how long it must hold and the action. The worker
keeps the streams (frames of the live camera, the camera's statistics, the live QC, the fluidics'
readings, the liquid budget) and evaluates every check EVERY_S: a check is off while its condition
holds, tripped once off for hold_s without a break, and a return within the limits resets it. A
trip is an event (kept for steps.json and the job's result); ``warn`` says one line on the console,
every other action is handed to the run, which takes it from Guard.check().
"""

from __future__ import annotations

import logging
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable

log = logging.getLogger(__name__)

EVERY_S = 0.2                             # the checks are evaluated this often
FRAMES, FRAME_EVERY_S = 5, 0.1            # the walls on the background of the last 5 frames, one kept every 0.1 s
REFERENCE_S = 2.0                         # a self-referenced check measures its reference over this long
STALE_S = 0.5                             # no frame for this long: the camera gives none
NO_FLOW = 1.0                             # uL/min: a flow under this is none
NAMES = ("L", "M1", "M2")
ACTIONS = ("warn", "pause_and_ask", "repeat_step", "stop_at_rest")
PAUSE_REPEAT = ("pause_and_ask", "repeat_step")
CAMERA_FIELDS = ("walls", "scale", "frames", "fps", "qc_drops")
SET_PHASES = ("drift", "warmup", "step")  # the phases with set points on the fluidics


@dataclass(frozen=True)
class Check:
    """FIELD against its REFERENCE: off while CONDITION holds against LIMIT, tripped once off for
    HOLD_S without a break, then ACTION; THEN when still off another HOLD_S later. For SETTLE_S after
    a set point changes the readings are left alone."""

    field: str
    limit: float
    hold_s: float
    action: tuple[str, ...] = ("warn",)
    then: tuple[str, ...] = ()
    reference: str = "set"                # session | set | start (the run's own first seconds) | camera
    condition: str = "above"              # above | below | lost
    settle_s: float = 0.0
    unit: str = ""


CHECKS: tuple[Check, ...] = (
    Check("walls", 8.0, 3.0, PAUSE_REPEAT, reference="start", unit="px"),
    Check("scale", 2.0, 3.0, PAUSE_REPEAT, reference="start", unit="%"),
    Check("frames", 0.0, 2.0, PAUSE_REPEAT, reference="camera", condition="lost"),
    Check("fps", 95.0, 2.0, then=("stop_at_rest",), reference="camera", condition="below", unit="%"),
    Check("qc_drops", 10.0, 5.0, reference="start", unit="%"),
    Check("pressure", 2.0, 3.0, settle_s=5.0, unit="mbar"),
    Check("flow", 5.0, 3.0, reference="start", settle_s=3.0, unit="%"),
    Check("drift", 10.0, 0.0, ("pause_and_ask",), reference="session", unit="%"),
    Check("backflow", NO_FLOW, 3.0, condition="below", unit="uL/min"),
    Check("rest", 5.0, 15.0, unit="mbar"),
    Check("budget", 0.0, 0.0, ("stop_at_rest",)),
    Check("rate", 50.0, 3.0, reference="start", condition="below", settle_s=1.0, unit="%"),
    Check("cv", 20.0, 3.0, reference="start", unit="%"),
)


def checks_for(session: dict[str, Any] | None = None, overrides: dict[str, Any] | None = None) -> tuple[Check, ...]:
    """CHECKS with the session's ``guards`` (a dict in its details) and OVERRIDES applied, by field:
    a number is the limit, a dict any of limit, hold_s, settle_s, action, then; False drops the check."""
    checks = list(CHECKS)
    for given in (((session or {}).get("details") or {}).get("guards"), overrides):
        for name, value in (given or {}).items():
            matching = [c for c in checks if c.field == name]
            if not matching:
                raise ValueError(f"no guard check {name!r}: the checks are {', '.join(c.field for c in CHECKS)}")
            if value is False or value is None:
                checks = [c for c in checks if c.field != name]
                continue
            changes = {"limit": float(value)} if isinstance(value, (int, float)) else dict(value)
            for key in ("action", "then"):
                if key in changes:
                    changes[key] = (changes[key],) if isinstance(changes[key], str) else tuple(changes[key])
                    if unknown := set(changes[key]) - set(ACTIONS):
                        raise ValueError(f"no guard action {', '.join(sorted(unknown))}: the actions are {', '.join(ACTIONS)}")
            for key in ("limit", "hold_s", "settle_s"):
                if key in changes:
                    changes[key] = float(changes[key])
            checks = [replace(c, **changes) if c.field == name else c for c in checks]
    return tuple(checks)


@dataclass
class Sample:
    """What the streams show at one tick."""

    now: float
    walls: tuple[float, float] | None = None       # on the recent frames; None when none are found
    frame_at: float | None = None                  # when the camera's last frame arrived
    frames: int | None = None                      # the camera's frames since it went live
    camera_fps: float = 0.0                        # the camera's resulting rate
    qc: dict[str, Any] | None = None               # the live QC's summary
    pressures: list[float] = field(default_factory=list)
    flows: list[float] = field(default_factory=list)
    budget: list[str] = field(default_factory=list)   # the channels over their share


@dataclass
class Phase:
    """Where the run is: what is set on the fluidics and since when."""

    kind: str = "idle"                             # idle | lead | drift | warmup | step | rest | pause
    mode: str = "pressure"
    values: tuple[float, ...] | None = None
    step: int | None = None
    since: float = 0.0


@dataclass
class _State:
    off_since: float | None = None
    stage: int = 0


class GuardTrip(Exception):
    """A check tripped with an action for the run: pause_and_ask, repeat_step or stop_at_rest."""

    def __init__(self, event: dict[str, Any]) -> None:
        super().__init__(event["why"])
        self.event = event

    @property
    def field(self) -> str:
        return str(self.event["check"])

    @property
    def actions(self) -> tuple[str, ...]:
        return tuple(self.event["action"])

    @property
    def why(self) -> str:
        return str(self.event["why"])

    @property
    def headline(self) -> str:
        """The console line: a camera trip as the person knows it, any other with its check."""
        if self.field in ("walls", "scale"):
            return f"camera moved: {self.why}"
        if self.field == "frames":
            return f"camera lost: {self.why}"
        return f"guard: {self.why}"


class Guard:
    """The run guards' worker: CHECKS on the streams of CONTEXT's service, evaluated EVERY_S in a
    thread of its own from start() to close(). The run says where it is with begin(), polls check()
    while it holds, and pause()/resume() around a pause; the walls' reference is measured over the
    first REFERENCE_S of the first phase with flow, and again after each resume()."""

    def __init__(self, context: Any, checks: tuple[Check, ...] = CHECKS, *, mode: str = "pressure",
                 record: bool = True, rest_pressures: tuple[float, ...] = (),
                 session_walls: tuple[float, float] | None = None, say: Callable[[str], Any] = print,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.context, self.checks = context, tuple(checks)
        self.mode, self.record, self.rest = mode, record, tuple(float(v) for v in rest_pressures)
        self.session_walls = session_walls
        self.say, self.clock = say, clock
        self.events: list[dict[str, Any]] = []
        self.phase = Phase()
        self._states = [_State() for _ in self.checks]
        self._lock = threading.Lock()
        self._pending: dict[str, Any] | None = None
        self._paused = False
        self._frames: deque = deque(maxlen=FRAMES)
        self._frame_at = 0.0
        self._frames_lock = threading.Lock()
        self._unsubscribe: Callable[[], None] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._fps_history: deque = deque()
        self._qc_history: deque = deque()
        self._walls_ref: tuple[float, float] | None = None
        self._walls_samples: list[tuple[float, float]] = []
        self._reference_from: float | None = None
        self._flow_ref: list[float] | None = None
        self._flow_samples: list[list[float]] = []
        self._rate_ref: float | None = None

    # -- the run's side ---------------------------------------------------------------------------
    def start(self) -> None:
        if self.record:
            self._unsubscribe = self.context.service.engine("acquisition").subscribe_camera_frames(self._take)
        self._thread = threading.Thread(target=self._run, name="Guard", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5.0)
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def begin(self, kind: str, values: Any = None, step: int | None = None, mode: str | None = None) -> None:
        """The run enters phase KIND with VALUES set (in MODE, the run's unless given) for STEP; a trip
        handed over and not yet taken stays."""
        with self._lock:
            now = self.clock()
            self.phase = Phase(kind, mode or self.mode, tuple(float(v) for v in values) if values is not None else None,
                               step, now)
            self._reset_step()
            if kind in SET_PHASES and self.record and self._walls_ref is None and self._reference_from is None:
                self._reference_from = now

    def pause(self) -> None:
        """The run pauses: nothing is evaluated until resume()."""
        with self._lock:
            self._paused, self._pending = True, None
            self.phase = Phase("pause", self.phase.mode, None, self.phase.step, self.clock())
            self._reset_camera()
            self._reset_step()

    def resume(self) -> None:
        """The run goes on: the walls' reference is measured again over the next phase's first REFERENCE_S."""
        with self._lock:
            self._paused, self._pending = False, None
            self._reset_camera()

    def check(self) -> None:
        """Raise the GuardTrip a check handed the run, once."""
        with self._lock:
            event, self._pending = self._pending, None
        if event is not None:
            raise GuardTrip(event)

    def judge(self, name: str, value: float, why: str) -> dict[str, Any] | None:
        """Check NAME against VALUE now, outside the streams (the drift check): its event when it trips,
        its actions the caller's to take."""
        with self._lock:
            for check, state in zip(self.checks, self._states):
                if check.field == name:
                    return self._judge(check, state, (value, why), self.clock(), hand_over=False)
        return None

    def limit(self, name: str) -> float | None:
        return next((c.limit for c in self.checks if c.field == name), None)

    def hold(self, name: str) -> float:
        return max((c.hold_s for c in self.checks if c.field == name), default=0.0)

    def settled(self, name: str) -> bool:
        """Whether NAME's checks are within their limits now."""
        with self._lock:
            return all(state.off_since is None for check, state in zip(self.checks, self._states) if check.field == name)

    # -- the streams ------------------------------------------------------------------------------
    def _take(self, frame: Any) -> None:
        now = self.clock()
        with self._frames_lock:
            if now - self._frame_at >= FRAME_EVERY_S:
                self._frames.append(frame)
                self._frame_at = now
        self.context.service.engine("acquisition").acknowledge_camera_frame()

    def _walls(self) -> tuple[float, float] | None:
        from admet.engines.opencv.detection import percentile_background
        from admet.engines.opencv.scale import wall_rows

        with self._frames_lock:
            frames = list(self._frames)
        if len(frames) < FRAMES or len({frame.shape for frame in frames}) != 1:
            return None
        return wall_rows(percentile_background([gray(frame) for frame in frames]))

    def sample(self) -> Sample:
        """The streams now."""
        engine = self.context.service.engine("acquisition")
        sample = Sample(self.clock())
        if self.record:
            sample.walls = self._walls()
            stats = engine.camera_stats()
            sample.frame_at = stats.get("latest_frame_monotonic") or (self._frame_at or None)
            sample.frames = stats.get("total_frames")
            sample.camera_fps = float(stats.get("camera_fps") or 0.0)
            sample.qc = engine.camera_qc()
        sample.pressures, sample.flows = _means(engine.recent_snapshots(), 0.5)
        budget = getattr(self.context, "budget", None)
        sample.budget = list(budget.tripped) if budget is not None else []
        return sample

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self._paused:
                    self.evaluate(self.sample())
            except Exception:
                log.exception("the run guards could not evaluate their checks")
            self._stop.wait(EVERY_S)

    # -- the checks -------------------------------------------------------------------------------
    def evaluate(self, sample: Sample) -> list[dict[str, Any]]:
        """Every check against SAMPLE: the events tripped this tick."""
        with self._lock:
            if self._paused:
                return []
            self._references(sample)
            tripped = []
            for check, state in zip(self.checks, self._states):
                event = self._judge(check, state, self._read(check, sample), sample.now)
                if event is not None:
                    if check.field in ("walls", "scale", "frames") and sample.walls is not None:
                        event["walls"] = [round(w, 2) for w in sample.walls]
                    tripped.append(event)
            return tripped

    def _judge(self, check: Check, state: _State, reading: tuple[float | None, str] | None, now: float, *,
               hand_over: bool = True) -> dict[str, Any] | None:
        """The trip logic: READING (None when the check does not apply now) against CHECK; the event
        when it trips. Off must hold for hold_s without a break; a return within the limits resets."""
        if reading is None:
            state.off_since, state.stage = None, 0
            return None
        value, why = reading
        if check.condition == "lost":
            off = value is None
        else:
            off = value is not None and (value > check.limit if check.condition == "above" else value < check.limit)
        if not off:
            state.off_since, state.stage = None, 0
            return None
        if state.off_since is None:
            state.off_since = now
        stages = (check.action, check.then) if check.then else (check.action,)
        if state.stage >= len(stages) or now - state.off_since < check.hold_s * (state.stage + 1):
            return None
        state.stage += 1
        actions = stages[state.stage - 1]
        event = {"kind": "trip", "check": check.field, "at": datetime.now().isoformat(timespec="milliseconds"),
                 "stage": state.stage, "action": list(actions), "value": None if value is None else round(value, 3),
                 "limit": check.limit, "unit": check.unit, "hold_s": check.hold_s, "why": why,
                 "phase": self.phase.kind, "step": self.phase.step}
        if check.field in ("walls", "scale") and self._walls_ref is not None:
            event["reference"] = [round(w, 2) for w in self._walls_ref]
        self.events.append(event)
        if "warn" in actions:
            self.say(f"guard: {why}")
        if hand_over and set(actions) - {"warn"} and self._pending is None:
            self._pending, self._paused = event, True
        return event

    def _read(self, check: Check, sample: Sample) -> tuple[float | None, str] | None:
        """What CHECK's field reads in SAMPLE and how to say it; None when the check does not apply now."""
        name, phase = check.field, self.phase
        if name in ("walls", "scale", "frames", "fps", "qc_drops", "rate", "cv") and not self.record:
            return None
        if name == "frames":
            if sample.frame_at is None or sample.now - sample.frame_at > STALE_S:
                return None, "no frames from the camera"
            if sample.walls is None:
                return None, "no walls found"
            return float(sample.walls[1] - sample.walls[0]), "walls found"
        if name in ("walls", "scale"):
            if self._walls_ref is None or sample.walls is None:
                return None
            top, bottom = sample.walls[0] - self._walls_ref[0], sample.walls[1] - self._walls_ref[1]
            scale = ((sample.walls[1] - sample.walls[0]) / (self._walls_ref[1] - self._walls_ref[0]) - 1.0) * 100.0
            why = f"top wall {top:+.0f} px, bottom wall {bottom:+.0f} px, scale {scale:+.1f} %"
            return (max(abs(top), abs(bottom)) if name == "walls" else abs(scale)), why
        if name == "fps":
            if sample.camera_fps <= 0 or len(self._fps_history) < 2:
                return None
            (t0, n0), (t1, n1) = self._fps_history[0], self._fps_history[-1]
            if t1 - t0 < 1.0:
                return None
            rate = (n1 - n0) / (t1 - t0)
            value = rate / sample.camera_fps * 100.0
            return value, f"frame rate {rate:.0f} fps is {value:.1f} % of the camera's {sample.camera_fps:.0f} fps"
        if name == "qc_drops":
            if len(self._qc_history) < 2:
                return None
            (_t0, o0, d0), (_t1, o1, d1) = self._qc_history[0], self._qc_history[-1]
            if o1 - o0 < 3:
                return None
            value = (d1 - d0) / (o1 - o0) * 100.0
            return value, f"QC bursts dropped: {d1 - d0} of {o1 - o0} ({value:.0f} %)"
        settled = sample.now - phase.since >= check.settle_s
        if name == "pressure":
            if phase.kind not in SET_PHASES or phase.mode != "pressure" or not settled or not phase.values \
                    or len(sample.pressures) != len(phase.values):
                return None
            diffs = [p - s for p, s in zip(sample.pressures, phase.values)]
            i = max(range(len(diffs)), key=lambda k: abs(diffs[k]))
            return abs(diffs[i]), f"pressure off its set point: {NAMES[i]} {sample.pressures[i]:.1f} vs {phase.values[i]:.0f} mbar"
        if name == "flow":
            if self._flow_ref is None or len(sample.flows) != len(self._flow_ref):
                return None
            drifts = [(f - r) / abs(r) * 100.0 if abs(r) >= NO_FLOW else 0.0 for f, r in zip(sample.flows, self._flow_ref)]
            i = max(range(len(drifts)), key=lambda k: abs(drifts[k]))
            return abs(drifts[i]), (f"flow drift on {NAMES[i]}: {self._flow_ref[i]:.1f} -> {sample.flows[i]:.1f} uL/min "
                                    f"({drifts[i]:+.1f} %)")
        if name == "backflow":
            if phase.kind not in SET_PHASES or not settled or not phase.values or len(sample.flows) != len(phase.values):
                return None
            armed = [i for i, s in enumerate(phase.values)
                     if (s > self.rest[i] if phase.mode == "pressure" and i < len(self.rest) else s >= NO_FLOW)]
            if not armed:
                return None
            i = min(armed, key=lambda k: sample.flows[k])
            unit = "mbar" if phase.mode == "pressure" else "uL/min set"
            return sample.flows[i], f"backflow or no flow: {NAMES[i]} {sample.flows[i]:.1f} uL/min at {phase.values[i]:.0f} {unit}"
        if name == "rest":
            if phase.kind != "rest" or not self.rest or len(sample.pressures) != len(self.rest):
                return None
            value = max(abs(p - r) for p, r in zip(sample.pressures, self.rest))
            return value, f"rest not reached: pressures {[round(p, 1) for p in sample.pressures]} vs {list(self.rest)} mbar"
        if name == "budget":
            return float(len(sample.budget)), f"liquid budget spent on {', '.join(sample.budget)}"
        if name == "rate":
            if self._rate_ref is None or not sample.qc or not sample.qc.get("rate_hz"):
                return None
            rate = float(sample.qc["rate_hz"])
            value = rate / self._rate_ref * 100.0
            return value, f"rate {rate:.0f} Hz is {value:.0f} % of the step's first {self._rate_ref:.0f} Hz"
        if name == "cv":
            if phase.kind != "step" or not settled or not sample.qc or not sample.qc.get("n"):
                return None
            cv = float(sample.qc.get("cv_percent") or 0.0)
            return cv, f"CV {cv:.1f} % over the live QC's window"
        return None

    def _references(self, sample: Sample) -> None:
        """The streams' histories and the self-measured references, from SAMPLE."""
        if self.record:
            if sample.frames is not None and sample.frame_at is not None:
                if not self._fps_history or self._fps_history[-1][0] != sample.frame_at:
                    self._fps_history.append((sample.frame_at, sample.frames))
                while self._fps_history and sample.frame_at - self._fps_history[0][0] > max(2.0, self.hold("fps")):
                    self._fps_history.popleft()
            if sample.qc is not None:
                self._qc_history.append((sample.now, int(sample.qc.get("bursts_offered") or 0),
                                         int(sample.qc.get("bursts_dropped") or 0)))
                while self._qc_history and sample.now - self._qc_history[0][0] > self.hold("qc_drops"):
                    self._qc_history.popleft()
            if self._reference_from is not None and self._walls_ref is None:
                self._camera_reference(sample)
        if self.phase.kind == "step" and self.phase.mode == "pressure" and self._flow_ref is None:
            settle = next((c.settle_s for c in self.checks if c.field == "flow"), 0.0)
            if sample.now - self.phase.since >= settle and len(sample.flows) == len(self.phase.values or ()):
                self._flow_samples.append(list(sample.flows))
                if sample.now - self.phase.since >= settle + REFERENCE_S and len(self._flow_samples) >= 3:
                    self._flow_ref = [statistics.fmean(column) for column in zip(*self._flow_samples)]
        if self.phase.kind == "step" and self.record and self._rate_ref is None and sample.qc:
            settle = next((c.settle_s for c in self.checks if c.field == "rate"), 0.0)
            rate = float(sample.qc.get("rate_hz") or 0.0)
            if sample.now - self.phase.since >= settle and rate > 0 and int(sample.qc.get("bursts") or 0) >= 1:
                self._rate_ref = rate

    def _camera_reference(self, sample: Sample) -> None:
        if sample.walls is not None:
            self._walls_samples.append(sample.walls)
        if sample.now - self._reference_from < REFERENCE_S or len(self._walls_samples) < 3:
            return
        top = statistics.median(w[0] for w in self._walls_samples)
        bottom = statistics.median(w[1] for w in self._walls_samples)
        self._walls_ref = (top, bottom)
        event = {"kind": "reference", "check": "walls", "at": datetime.now().isoformat(timespec="milliseconds"),
                 "walls": [round(top, 2), round(bottom, 2)], "session": list(self.session_walls) if self.session_walls else None,
                 "phase": self.phase.kind, "step": self.phase.step}
        line = f"walls at {top:.1f} and {bottom:.1f} px, {bottom - top:.1f} px apart"
        if self.session_walls:
            scale = ((bottom - top) / (self.session_walls[1] - self.session_walls[0]) - 1.0) * 100.0
            event["scale_vs_session_percent"] = round(scale, 2)
            line += f" (the session's {self.session_walls[0]:.1f} and {self.session_walls[1]:.1f}: scale {scale:+.1f} %)"
        self.events.append(event)
        self.say(f"guard: {line}")

    def _reset_camera(self) -> None:
        with self._frames_lock:
            self._frames.clear()
        self._walls_ref, self._walls_samples, self._reference_from = None, [], None
        self._fps_history.clear()
        self._qc_history.clear()
        for check, state in zip(self.checks, self._states):
            if check.field in CAMERA_FIELDS:
                state.off_since, state.stage = None, 0

    def _reset_step(self) -> None:
        self._flow_ref, self._flow_samples, self._rate_ref = None, [], None
        for check, state in zip(self.checks, self._states):
            if check.field not in CAMERA_FIELDS:
                state.off_since, state.stage = None, 0


def _means(snaps: list[Any], seconds: float) -> tuple[list[float], list[float]]:
    """Each channel's mean pressure and flow over the last SECONDS of SNAPS."""
    if not snaps:
        return [], []
    snaps = [s for s in snaps if s.elapsed_s >= snaps[-1].elapsed_s - seconds] or snaps[-1:]
    return tuple([statistics.fmean(column) for column in zip(*(getattr(s, kind) for s in snaps))]
                 for kind in ("pressures", "flows"))


def gray(frame: Any) -> Any:
    import cv2

    return frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
