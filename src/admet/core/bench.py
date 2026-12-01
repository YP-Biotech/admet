"""admet bench: the rig put through its paces, each target a set of checks with a pass or a fail.

camera     the camera alone, one consumer added a stage at a time (see camera.bench)
fluidics   the Fluigent alone, through the protocol engine: a profile of setpoints, then the run's
           timeline read back for gaps, response, accuracy and noise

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

TARGETS = ("camera", "fluidics")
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


def bench_home(home: Any) -> Path:
    """A home of the bench's own, with the rig's settings: nothing it records lands in the real data."""
    from admet.core.home import AdmetHome

    root = Path(tempfile.mkdtemp(prefix="admet_bench_"))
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
