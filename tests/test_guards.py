"""Run guards: the check list as data, the trip logic on synthetic streams, the self-measured references."""

import time
import unittest
from types import SimpleNamespace

from admet import guards
from admet.guards import CHECKS, Check, Guard, GuardTrip, Sample, checks_for

REST = (37.0, 25.0, 40.0)
STEP = (790.0, 410.0, 520.0)


class Streams:
    """Synthetic streams on a fake clock: the guard sees what each field is set to, every 0.2 s."""

    def __init__(self):
        self.now = 0.0
        self.walls = (15.0, 65.0)
        self.frames_ok, self.frames, self.frame_at = True, 0, 0.0
        self.fps, self.camera_fps = 1000.0, 1000.0
        self.qc = None
        self.pressures, self.flows = list(STEP), [300.0, 40.0, 40.0]
        self.budget = []
        self.guard = None

    def sample(self):
        if self.frames_ok:
            self.frames, self.frame_at = self.frames + int(self.fps * 0.2), self.now
        return Sample(self.now, walls=self.walls, frame_at=self.frame_at, frames=self.frames, camera_fps=self.camera_fps,
                      qc=dict(self.qc) if self.qc else None, pressures=list(self.pressures), flows=list(self.flows),
                      budget=list(self.budget))

    def tick(self, seconds):
        """SECONDS of evaluation from now: the events tripped."""
        events = []
        for _ in range(int(round(seconds / 0.2))):
            self.now = round(self.now + 0.2, 6)
            events += self.guard.evaluate(self.sample())
        return events


def make(checks=CHECKS, **given):
    said, streams = [], Streams()
    options = dict(mode="pressure", record=True, rest_pressures=REST) | given
    guard = Guard(SimpleNamespace(service=None, budget=None), checks, say=said.append, clock=lambda: streams.now,
                  **options)
    streams.guard = guard
    return guard, streams, said


def trips(events, check=None):
    return [e for e in events if e["kind"] == "trip" and (check is None or e["check"] == check)]


class CheckListTests(unittest.TestCase):
    def test_the_default_list_has_every_check_of_the_design_with_its_limit_hold_and_action(self):
        table = {c.field: (c.limit, c.hold_s, c.action, c.then) for c in CHECKS}
        self.assertEqual(table["walls"], (8.0, 3.0, ("pause_and_ask", "repeat_step"), ()))
        self.assertEqual(table["scale"], (2.0, 3.0, ("pause_and_ask", "repeat_step"), ()))
        self.assertEqual(table["frames"], (0.0, 2.0, ("pause_and_ask", "repeat_step"), ()))
        self.assertEqual(table["fps"], (95.0, 2.0, ("warn",), ("stop_at_rest",)))
        self.assertEqual(table["qc_drops"], (10.0, 5.0, ("warn",), ()))
        self.assertEqual(table["pressure"], (2.0, 3.0, ("warn",), ()))
        self.assertEqual(table["flow"], (5.0, 3.0, ("warn",), ()))
        self.assertEqual(table["drift"], (10.0, 0.0, ("pause_and_ask",), ()))
        self.assertEqual(table["backflow"], (1.0, 3.0, ("warn",), ()))
        self.assertEqual(table["rest"], (5.0, 15.0, ("warn",), ()))
        self.assertEqual(table["budget"], (0.0, 0.0, ("stop_at_rest",), ()))
        self.assertEqual(table["rate"], (50.0, 3.0, ("warn",), ()))
        self.assertEqual(table["cv"], (20.0, 3.0, ("warn",), ()))
        self.assertTrue(all(set(c.action) | set(c.then) <= set(guards.ACTIONS) for c in CHECKS))

    def test_a_session_s_guards_and_a_job_s_overrides_change_limits_holds_and_actions_or_drop_a_check(self):
        session = {"details": {"guards": {"walls": 12, "fps": {"action": "warn", "then": []}}}}
        checks = {c.field: c for c in checks_for(session, {"walls": {"hold_s": 4}, "cv": False, "rest": {"hold_s": 1}})}
        self.assertEqual((checks["walls"].limit, checks["walls"].hold_s, checks["walls"].action),
                         (12.0, 4.0, ("pause_and_ask", "repeat_step")))
        self.assertEqual((checks["fps"].action, checks["fps"].then), (("warn",), ()))
        self.assertEqual(checks["rest"].hold_s, 1.0)
        self.assertNotIn("cv", checks)
        self.assertEqual(checks_for(), CHECKS)
        self.assertEqual(checks_for(None, {"scale": 3}), tuple(Check("scale", 3.0, 3.0, ("pause_and_ask", "repeat_step"),
                                                                     reference="start", unit="%") if c.field == "scale" else c
                                                               for c in CHECKS))
        with self.assertRaisesRegex(ValueError, "no guard check 'wall'"):
            checks_for(None, {"wall": 1})
        with self.assertRaisesRegex(ValueError, "no guard action skip"):
            checks_for(None, {"rate": {"action": ["warn", "skip"]}})


class CameraCheckTests(unittest.TestCase):
    def test_the_walls_reference_is_measured_once_the_fluids_move_and_a_move_trips_after_its_hold(self):
        guard, streams, said = make(session_walls=(15.0, 64.0))
        guard.begin("lead")
        self.assertEqual(streams.tick(3.0), [])
        self.assertEqual(guard.events, [])                                   # at rest: nothing to measure against
        guard.begin("step", STEP, 1)
        streams.tick(1.8)
        self.assertEqual(guard.events, [])
        streams.tick(0.4)
        reference, = guard.events
        self.assertEqual((reference["kind"], reference["walls"], reference["session"], reference["step"]),
                         ("reference", [15.0, 65.0], [15.0, 64.0], 1))
        self.assertAlmostEqual(reference["scale_vs_session_percent"], 2.04, places=2)
        self.assertEqual(said, ["guard: walls at 15.0 and 65.0 px, 50.0 px apart (the session's 15.0 and 64.0: scale +2.0 %)"])
        streams.walls = (18.0, 68.0)                                         # 3 px: fine now
        self.assertEqual(streams.tick(5.0), [])
        streams.walls = (25.0, 75.0)                                         # 10 px
        self.assertEqual(streams.tick(2.8), [])
        trip, = streams.tick(0.4)
        self.assertEqual((trip["check"], trip["action"], trip["value"], trip["limit"], trip["stage"], trip["step"]),
                         ("walls", ["pause_and_ask", "repeat_step"], 10.0, 8.0, 1, 1))
        self.assertEqual((trip["why"], trip["reference"], trip["walls"]),
                         ("top wall +10 px, bottom wall +10 px, scale +0.0 %", [15.0, 65.0], [25.0, 75.0]))
        self.assertEqual(said[1:], [])                                       # the run says it, not the worker
        guard.begin("step", STEP, 2)                                         # a phase change keeps the trip for the run
        self.assertEqual(streams.tick(1.0), [])
        with self.assertRaises(GuardTrip) as caught:
            guard.check()
        self.assertEqual((caught.exception.field, caught.exception.actions, caught.exception.headline),
                         ("walls", ("pause_and_ask", "repeat_step"), "camera moved: top wall +10 px, bottom wall +10 px, scale +0.0 %"))
        guard.check()                                                        # handed over once
        self.assertEqual(streams.tick(3.0), [])                              # paused until the run resumes

    def test_a_blip_resets_the_hold_and_the_scale_has_its_own_limit(self):
        guard, streams, _said = make()
        guard.begin("step", STEP, 1)
        streams.tick(2.2)
        for _ in range(4):                                                   # 2.8 s off, 0.2 s back, again and again
            streams.walls = (25.0, 75.0)
            self.assertEqual(streams.tick(2.8), [])
            streams.walls = (15.0, 65.0)
            self.assertEqual(streams.tick(0.2), [])
        streams.walls = (15.0, 65.9)                                         # +1.8 %
        self.assertEqual(streams.tick(5.0), [])
        streams.walls = (15.0, 66.5)                                         # +3 %, under 8 px
        trip, = streams.tick(3.2)
        self.assertEqual((trip["check"], trip["why"]), ("scale", "top wall +0 px, bottom wall +2 px, scale +3.0 %"))
        self.assertAlmostEqual(trip["value"], 3.0)

    def test_after_a_window_the_reference_is_measured_again_so_the_new_position_does_not_trip(self):
        guard, streams, _said = make()
        guard.begin("step", STEP, 1)
        streams.tick(2.2)
        streams.walls = (25.0, 75.0)
        streams.tick(3.2)
        with self.assertRaises(GuardTrip):
            guard.check()
        guard.pause()
        guard.resume()
        self.assertEqual(streams.tick(1.0), [])                              # no reference yet: nothing compared
        guard.begin("warmup", STEP, 1)
        streams.tick(1.0)
        guard.begin("step", STEP, 1)                                         # the reference window spans the phases
        streams.tick(1.2)
        references = [e for e in guard.events if e["kind"] == "reference"]
        self.assertEqual([r["walls"] for r in references], [[15.0, 65.0], [25.0, 75.0]])
        self.assertEqual(streams.tick(10.0), [])
        streams.walls = (16.0, 66.0)                                         # 9 px from the first, 9 back towards it
        self.assertEqual(trips(streams.tick(3.2), "walls")[0]["why"], "top wall -9 px, bottom wall -9 px, scale +0.0 %")

    def test_lost_walls_or_no_frames_trip_after_their_hold_and_without_a_recording_the_camera_is_not_watched(self):
        guard, streams, _said = make()
        guard.begin("step", STEP, 1)
        streams.walls = None
        self.assertEqual(streams.tick(1.8), [])
        trip, = streams.tick(0.4)
        self.assertEqual((trip["check"], trip["why"], trip["value"]), ("frames", "no walls found", None))
        self.assertEqual(GuardTrip(trip).headline, "camera lost: no walls found")
        guard.resume()
        streams.walls = (15.0, 65.0)
        streams.frames_ok = False                                            # the camera stops delivering
        self.assertEqual(streams.tick(2.4), [])                              # stale after 0.5 s, then 2 s
        trip, = streams.tick(0.4)
        self.assertEqual((trip["check"], trip["why"]), ("frames", "no frames from the camera"))

        guard, streams, _said = make(record=False)
        guard.begin("step", STEP, 1)
        streams.walls, streams.fps = None, 100.0
        self.assertEqual(streams.tick(10.0), [])
        self.assertEqual(guard.events, [])

    def test_a_low_frame_rate_warns_then_stops_the_run_at_rest(self):
        guard, streams, said = make()
        guard.begin("step", STEP, 1)
        streams.fps = 900.0                                                  # 90 % of the camera's 1000
        self.assertEqual(streams.tick(2.8), [])                              # a second of history, then the 2 s hold
        warn, = streams.tick(0.4)
        self.assertEqual((warn["check"], warn["action"], warn["stage"]), ("fps", ["warn"], 1))
        self.assertAlmostEqual(warn["value"], 90.0)
        self.assertEqual(said[-1], "guard: frame rate 900 fps is 90.0 % of the camera's 1000 fps")
        guard.check()                                                        # a warn is not handed over
        self.assertEqual(streams.tick(1.6), [])
        stop, = streams.tick(0.4)
        self.assertEqual((stop["check"], stop["action"], stop["stage"]), ("fps", ["stop_at_rest"], 2))
        with self.assertRaises(GuardTrip) as caught:
            guard.check()
        self.assertEqual(caught.exception.headline, "guard: frame rate 900 fps is 90.0 % of the camera's 1000 fps")
        guard, streams, _said = make()
        guard.begin("step", STEP, 1)
        streams.fps = 960.0                                                  # 96 %: fine
        self.assertEqual(streams.tick(10.0), [])

    def test_qc_bursts_dropped_over_the_window_warn(self):
        guard, streams, said = make()
        guard.begin("step", STEP, 1)
        streams.qc = {"bursts_offered": 0, "bursts_dropped": 0, "rate_hz": 0.0}
        for second in range(1, 12):
            streams.qc = {"bursts_offered": second, "bursts_dropped": second // 4, "rate_hz": 0.0}
            events = streams.tick(1.0)
            if second < 9:
                self.assertEqual(events, [], second)
            elif second == 9:
                warn, = events
                self.assertEqual((warn["check"], warn["why"]), ("qc_drops", "QC bursts dropped: 1 of 5 (20 %)"))
        self.assertEqual(said[1:], ["guard: QC bursts dropped: 1 of 5 (20 %)"])     # after the walls' reference


class FluidicsCheckTests(unittest.TestCase):
    def test_pressure_off_its_set_point_warns_after_settling_and_resets_when_back(self):
        guard, streams, said = make(record=False)
        guard.begin("step", STEP, 1)
        streams.pressures = [790.0, 406.0, 520.0]
        self.assertEqual(streams.tick(7.8), [])                              # 5 s to settle, then the 3 s hold
        warn, = streams.tick(0.4)
        self.assertEqual((warn["check"], warn["why"], warn["value"]),
                         ("pressure", "pressure off its set point: M1 406.0 vs 410 mbar", 4.0))
        self.assertEqual(said, ["guard: pressure off its set point: M1 406.0 vs 410 mbar"])
        self.assertEqual(streams.tick(10.0), [])                             # one line per trip
        streams.pressures = [790.0, 409.0, 520.0]
        streams.tick(1.0)
        self.assertTrue(guard.settled("pressure"))
        streams.pressures = [790.0, 406.0, 520.0]
        self.assertEqual(len(streams.tick(3.4)), 1)
        guard, streams, _said = make(record=False, mode="flow")              # by flow the pressure is free
        guard.begin("step", (300.0, 40.0, 40.0), 1)
        streams.pressures = [1.0, 1.0, 1.0]
        self.assertEqual(streams.tick(10.0), [])

    def test_flow_drift_within_a_step_is_against_the_step_s_own_first_seconds(self):
        guard, streams, said = make(record=False)
        guard.begin("step", STEP, 1)
        streams.flows = [300.0, 40.0, 40.0]
        streams.tick(5.2)                                                    # 3 s to settle, 2 s of reference
        streams.flows = [300.0, 37.0, 40.0]                                  # -7.5 %
        self.assertEqual(streams.tick(2.8), [])
        warn, = streams.tick(0.4)
        self.assertEqual((warn["check"], warn["why"]), ("flow", "flow drift on M1: 40.0 -> 37.0 uL/min (-7.5 %)"))
        self.assertAlmostEqual(warn["value"], 7.5)
        guard.begin("step", STEP, 2)                                         # a new step, a new reference
        self.assertEqual(streams.tick(10.0), [])
        streams.flows = [300.0, 38.5, 40.0]                                  # 4 % from 37: fine
        self.assertEqual(streams.tick(5.0), [])

    def test_backflow_or_no_flow_warns_only_on_a_channel_with_pressure_above_its_rest(self):
        guard, streams, said = make(record=False)
        guard.begin("step", STEP, 1)
        streams.flows = [300.0, -0.3, 40.0]
        self.assertEqual(streams.tick(2.8), [])
        warn, = streams.tick(0.4)
        self.assertEqual((warn["check"], warn["why"]), ("backflow", "backflow or no flow: M1 -0.3 uL/min at 410 mbar"))
        guard.begin("step", (790.0, 25.0, 520.0), 2)                        # M1 at its rest pressure: no flow is right
        streams.pressures, streams.flows = [790.0, 25.0, 520.0], [300.0, 0.0, 40.0]
        self.assertEqual(streams.tick(10.0), [])
        guard, streams, _said = make(record=False, mode="flow")
        guard.begin("step", (300.0, 40.0, 40.0), 1)
        streams.flows = [300.0, 0.2, 40.0]
        self.assertEqual(trips(streams.tick(3.4), "backflow")[0]["why"], "backflow or no flow: M1 0.2 uL/min at 40 uL/min set")

    def test_the_rest_check_is_held_up_to_its_hold_then_warns(self):
        guard, streams, said = make(record=False)
        guard.begin("rest", REST)
        streams.pressures = [60.0, 25.0, 40.0]
        self.assertEqual(guard.hold("rest"), 15.0)
        streams.tick(1.0)
        self.assertFalse(guard.settled("rest"))
        self.assertEqual(streams.tick(13.8), [])
        warn, = streams.tick(0.4)
        self.assertEqual((warn["check"], warn["why"]), ("rest", "rest not reached: pressures [60.0, 25.0, 40.0] vs [37.0, 25.0, 40.0] mbar"))
        streams.pressures = [38.0, 25.0, 40.0]
        streams.tick(0.4)
        self.assertTrue(guard.settled("rest"))

    def test_the_drift_between_runs_is_judged_through_the_worker_and_the_budget_stop_is_listed(self):
        guard, streams, said = make(record=False)
        self.assertIsNone(guard.judge("drift", 8.0, "the chip drifted 8.0 % from the session"))
        event = guard.judge("drift", 12.0, "the chip drifted 12.0 % from the session")
        self.assertEqual((event["check"], event["action"], event["value"], event["limit"]), ("drift", ["pause_and_ask"], 12.0, 10.0))
        guard.check()                                                        # judged: the caller takes the action
        self.assertEqual(guard.limit("drift"), 10.0)
        self.assertEqual(said, [])
        streams.budget = ["oil"]
        stop, = streams.tick(0.2)
        self.assertEqual((stop["check"], stop["action"], stop["why"]), ("budget", ["stop_at_rest"], "liquid budget spent on oil"))
        with self.assertRaises(GuardTrip):
            guard.check()


class LiveQCCheckTests(unittest.TestCase):
    def test_a_rate_collapse_or_a_high_cv_warns(self):
        guard, streams, said = make()
        guard.begin("step", STEP, 1)
        streams.qc = {"rate_hz": 1500.0, "bursts": 3, "cv_percent": 5.0, "n": 100}
        streams.tick(1.2)                                                    # the rate a second into the step
        streams.qc = {"rate_hz": 600.0, "bursts": 5, "cv_percent": 5.0, "n": 100}
        self.assertEqual(streams.tick(2.8), [])
        warn, = streams.tick(0.4)
        self.assertEqual((warn["check"], warn["why"]), ("rate", "rate 600 Hz is 40 % of the step's first 1500 Hz"))
        streams.qc = {"rate_hz": 1400.0, "bursts": 5, "cv_percent": 25.0, "n": 100}
        warn, = streams.tick(3.4)
        self.assertEqual((warn["check"], warn["why"]), ("cv", "CV 25.0 % over the live QC's window"))
        self.assertEqual(said[1:], ["guard: rate 600 Hz is 40 % of the step's first 1500 Hz",
                                    "guard: CV 25.0 % over the live QC's window"])
        guard.begin("rest", REST)
        self.assertEqual(streams.tick(5.0), [])


class WorkerTests(unittest.TestCase):
    def test_the_worker_samples_the_engine_s_streams_and_finds_the_walls_on_the_frames_it_keeps(self):
        from admet.engines.acquisition.camera import simulated

        taken = []
        snaps = [SimpleNamespace(elapsed_s=1.0, pressures=[700.0, 300.0, 400.0], flows=[300.0, 40.0, 40.0]),
                 SimpleNamespace(elapsed_s=1.2, pressures=[720.0, 300.0, 400.0], flows=[300.0, 42.0, 40.0]),
                 SimpleNamespace(elapsed_s=2.0, pressures=[790.0, 410.0, 520.0], flows=[300.0, 40.0, 40.0])]
        engine = SimpleNamespace(camera_stats=lambda: {"latest_frame_monotonic": 9.9, "total_frames": 4000, "camera_fps": 1000.0},
                                 camera_qc=lambda: {"rate_hz": 1200.0}, recent_snapshots=lambda: snaps,
                                 subscribe_camera_frames=lambda callback: taken.append(callback) or (lambda: taken.clear()),
                                 acknowledge_camera_frame=lambda: None)
        context = SimpleNamespace(service=SimpleNamespace(engine=lambda name: engine), budget=SimpleNamespace(tripped=["m1"]))
        clock = [10.0]
        guard = Guard(context, mode="pressure", record=True, rest_pressures=REST, say=lambda line: None, clock=lambda: clock[0])
        guard.start()
        try:
            take, = taken
            for frame in simulated.frames_at(320, 80, 0, 0, count=12):      # 12 frames, 5 kept: one every 0.1 s
                take(frame)
                clock[0] += 0.05
            sample = guard.sample()
        finally:
            guard.close()
        self.assertEqual(taken, [])
        self.assertEqual((sample.frame_at, sample.frames, sample.camera_fps, sample.qc, sample.budget),
                         (9.9, 4000, 1000.0, {"rate_hz": 1200.0}, ["m1"]))
        self.assertEqual(sample.pressures, [790.0, 410.0, 520.0])           # the last 0.5 s of readings
        self.assertEqual(sample.flows, [300.0, 40.0, 40.0])
        self.assertEqual([round(w) for w in sample.walls], [15, 65])

    def test_the_worker_thread_evaluates_on_its_own_until_closed(self):
        engine = SimpleNamespace(recent_snapshots=lambda: [])
        context = SimpleNamespace(service=SimpleNamespace(engine=lambda name: engine), budget=SimpleNamespace(tripped=["oil"]))
        guard = Guard(context, mode="pressure", record=False, rest_pressures=REST, say=lambda line: None)
        guard.start()
        try:
            end = time.monotonic() + 5
            while not guard.events and time.monotonic() < end:
                time.sleep(0.02)
        finally:
            guard.close()
        self.assertEqual([(e["check"], e["action"]) for e in guard.events], [("budget", ["stop_at_rest"])])
        with self.assertRaises(GuardTrip):
            guard.check()


if __name__ == "__main__":
    unittest.main()
