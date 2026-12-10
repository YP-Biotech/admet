"""Built-in rig commands: stepped runs that always end at rest, the collection vessel, IPA corrections, the
session setup with its rest pressures and liquid budget."""

import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from admet import guards, rig_commands
from admet.agent import Budget, Cancelled
from admet.core.home import AdmetHome
from admet.core.service import Admet
from admet.kernel.words import session_words
from admet.rig_commands import REST, Context, SessionStore, rate_hz, rig_corrections


def quick_rest_check():
    """The rest check with a short hold: the simulated fluidics' pressures lag, and a test is not
    left waiting the 15 s a run gives them."""
    checks = tuple(replace(c, hold_s=0.2) if c.field == "rest" else c for c in guards.CHECKS)
    return mock.patch.object(guards, "CHECKS", checks)


def vessel_lines(text):
    """The vessel announcements among the printed lines."""
    return [line for line in text.splitlines() if line.startswith("#####")]


def pressures_set(run):
    """The pressures each channel was given, in order."""
    given = {0: [], 1: [], 2: []}
    for call in run.call_args_list:
        if call.args[1] == "set_channel_pressure":
            given[call.args[2]["channel_index"]].append(call.args[2]["channel_pressure_mbar"])
    return given


class SteppedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = AdmetHome(tmp.name).ensure()
        self.service = Admet(home=home.root)
        self.out = Path(tmp.name)
        self.enterContext(quick_rest_check())

    def test_each_step_is_applied_and_the_run_ends_at_rest_even_when_cancelled_midway(self):
        steps = [(790, 410, 520), (790, 360, 470)]
        with mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            result = rig_commands.stepped(Context(self.service, self.out), steps, hold_s=0.3, record=False,
                                          simulated=True)
        self.assertEqual([step["pressure"] for step in result["steps"]],
                         [list(map(float, s)) for s in steps])
        self.assertEqual({len(step["pressures"]) for step in result["steps"]}, {3})
        self.assertEqual([given[-1] for given in pressures_set(run).values()], list(REST))
        self.assertEqual(result["rest"]["target"], list(REST))
        self.assertIsNone(result["recording"])
        self.assertFalse(self.service.state()["fluidics"])

        calls = []

        def check():
            calls.append(1)
            if len(calls) > 8:
                raise Cancelled("cancelled")

        with mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            with self.assertRaises(Cancelled):
                rig_commands.stepped(Context(self.service, self.out, check), steps, hold_s=5, record=False,
                                     simulated=True)
        given = pressures_set(run)
        self.assertEqual(given[1][0], 410.0)                          # the first step was applied
        self.assertNotIn(360.0, given[1])                             # the second never came
        self.assertEqual([values[-1] for values in given.values()], list(REST))
        self.assertFalse(self.service.state()["fluidics"])

    def test_each_step_s_place_in_time_goes_to_steps_json(self):
        import json
        from datetime import datetime

        before = datetime.now()
        rig_commands.stepped(Context(self.service, self.out), [(790, 410, 520), (790, 360, 470)], hold_s=0.3,
                             record=False, simulated=True)
        rig_commands.stepped(Context(self.service, self.out), [(700, 300, 400)], hold_s=0.2, record=False,
                             simulated=True)
        document = json.loads((self.out / "steps.json").read_text())
        steps = document["steps"]
        self.assertIn("wall clock", document["clock"])
        self.assertEqual([(s["name"], s["values"]) for s in steps],
                         [("step 1", [790.0, 410.0, 520.0]), ("step 2", [790.0, 360.0, 470.0]),
                          ("step 1", [700.0, 300.0, 400.0])])
        started = [datetime.fromisoformat(s["started_at"]) for s in steps]
        ended = [datetime.fromisoformat(s["ended_at"]) for s in steps]
        self.assertTrue(before <= started[0] < ended[0] <= started[1] < ended[1] <= started[2] < ended[2])
        self.assertAlmostEqual((ended[0] - started[0]).total_seconds(), 0.3, delta=0.15)
        self.assertEqual(steps[0]["start_s"], 0.0)                     # no recording: from the first step
        self.assertAlmostEqual(steps[1]["start_s"], (started[1] - started[0]).total_seconds(), places=2)

    def test_a_step_needs_three_values(self):
        with self.assertRaisesRegex(ValueError, "three values"):
            rig_commands.stepped(Context(self.service, self.out), [(1, 2)], record=False, simulated=True)

    def test_collect_says_the_vessel_at_each_phase_from_the_step_s_number_and_marks_the_steps(self):
        steps = [(790, 410, 520), (790, 360, 470), (700, 300, 400), (600, 200, 300)]
        with redirect_stdout(io.StringIO()) as shown:
            result = rig_commands.stepped(Context(self.service, self.out), steps, hold_s=0.05, record=False,
                                          guards=False, simulated=True, collect=[3, 2])
        self.assertEqual(vessel_lines(shown.getvalue()), [
            "##### WASTE vessel under the outlet #####",
            "##### step 1: WASTE vessel #####",
            "##### NOW switch to the CLEAN vessel #####",
            "##### step 2: CLEAN vessel (collect) #####",
            "##### step 3: CLEAN vessel (collect) #####",
            "##### NOW switch to the WASTE vessel #####",
            "##### step 4: WASTE vessel #####",
            "##### done: remove the vessel #####"])
        self.assertIn("steps 2, 3 collected into the CLEAN vessel", shown.getvalue())
        self.assertEqual(result["collected_steps"], [2, 3])
        self.assertAlmostEqual(result["collected_s"], 0.1, delta=0.08)
        document = json.loads((self.out / "steps.json").read_text())
        self.assertEqual([(s["name"], s["collected"]) for s in document["steps"]],
                         [("step 1", False), ("step 2", True), ("step 3", True), ("step 4", False)])

        (self.out / "steps.json").unlink()
        with redirect_stdout(io.StringIO()) as shown:
            result = rig_commands.stepped(Context(self.service, self.out), steps[:2], hold_s=0.05, record=False,
                                          guards=False, simulated=True)
        self.assertEqual(vessel_lines(shown.getvalue()), [])
        self.assertNotIn("collected", shown.getvalue())
        self.assertNotIn("collected_steps", result)
        self.assertNotIn("collected", json.loads((self.out / "steps.json").read_text())["steps"][0])
        with self.assertRaisesRegex(ValueError, r"collect names steps 1 to 2, not \[5\]"):
            rig_commands.stepped(Context(self.service, self.out), steps[:2], record=False, simulated=True, collect=[5])

    def test_the_vessel_lines_are_the_same_after_a_guard_pause_and_a_repeated_step(self):
        tripped = []

        class Worker:
            """A guard worker that trips step 2 once with a pause and a repeat."""

            def __init__(self, context, checks, **given):
                self.events, self.phase = [], None

            def begin(self, kind, values=None, step=None, mode=None):
                self.phase = (kind, step)

            def check(self):
                if self.phase == ("step", 2) and not tripped:
                    tripped.append(1)
                    raise guards.GuardTrip({"check": "pressure", "action": ["pause_and_ask", "repeat_step"],
                                            "why": "pressure off its set point", "step": 2})

            def __getattr__(self, name):
                return lambda *a, **k: {"settled": True, "hold": 0.0}.get(name)

        steps = [(790, 410, 520), (790, 360, 470), (700, 300, 400), (600, 200, 300)]
        asked = []
        with mock.patch.object(rig_commands, "WARMUP_S", 0.05), mock.patch.object(rig_commands, "Guard", Worker), \
                mock.patch.object(rig_commands, "_drift_check", lambda context, steps, *a: (steps, None)), \
                redirect_stdout(io.StringIO()) as shown:
            result = rig_commands.stepped(Context(self.service, self.out, wait_for_user=lambda *a, **k: asked.append(a) or True),
                                          steps, hold_s=0.05, record=False, simulated=True, collect=[2, 3])
        self.assertEqual(len(asked), 1)
        self.assertEqual(vessel_lines(shown.getvalue()), [
            "##### WASTE vessel under the outlet #####",
            "##### step 1: WASTE vessel #####",
            "##### NOW switch to the CLEAN vessel #####",
            "##### step 2: CLEAN vessel (collect) #####",
            "##### NOW switch to the WASTE vessel #####",
            "##### warm-up: WASTE vessel #####",
            "##### NOW switch to the CLEAN vessel #####",
            "##### step 2: CLEAN vessel (collect) #####",
            "##### step 3: CLEAN vessel (collect) #####",
            "##### NOW switch to the WASTE vessel #####",
            "##### step 4: WASTE vessel #####",
            "##### done: remove the vessel #####"])
        self.assertEqual([step["step"] for step in result["steps"]], [1, 2, 3, 4])
        self.assertEqual(result["collected_steps"], [2, 3])
        document = json.loads((self.out / "steps.json").read_text())
        self.assertEqual([(s["name"], s["collected"]) for s in document["steps"]],
                         [("step 1", False), ("step 2 (interrupted)", True), ("step 2", True), ("step 3", True),
                          ("step 4", False)])

    def test_a_stop_at_rest_action_ends_the_run_at_rest_with_the_reason(self):
        strict = {"pressure": {"hold_s": 0.0, "settle_s": 0.0, "action": "stop_at_rest"}}     # the simulated pressures lag
        with mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            with self.assertRaisesRegex(rig_commands.RunStopped, r"^guard: pressure off its set point: .*: the run ended at rest$"):
                rig_commands.stepped(Context(self.service, self.out), [(790, 410, 520)], hold_s=5, record=False,
                                     simulated=True, guards=strict)
        given = pressures_set(run)
        self.assertEqual(given[1][0], 410.0)
        self.assertEqual([values[-1] for values in given.values()], list(REST))
        self.assertFalse(self.service.state()["fluidics"])
        document = json.loads((self.out / "steps.json").read_text())
        self.assertEqual([s["name"] for s in document["steps"]], ["step 1 (interrupted)"])
        self.assertTrue(document["steps"][0]["interrupted"].startswith("guard: pressure off its set point"))
        trip, = [e for e in document["guard_events"] if e["kind"] == "trip"]
        self.assertEqual((trip["check"], trip["action"], trip["step"], trip["label"]), ("pressure", ["stop_at_rest"], 1, "stepped"))

    def test_a_pause_and_ask_without_repeat_step_asks_at_the_rig_and_goes_on_with_the_next_step(self):
        asked = []

        def wait_for_user(message, timeout_s=None, *, answer=False):
            asked.append(message)
            return len(asked) < 2                                            # the second question goes unanswered

        asking = {"pressure": {"hold_s": 0.0, "settle_s": 0.3, "action": "pause_and_ask"}}   # the warm-up is shorter
        with mock.patch.object(rig_commands, "WARMUP_S", 0.05), \
                mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            with self.assertRaisesRegex(rig_commands.RunStopped, "not confirmed at the rig in time"):
                rig_commands.stepped(Context(self.service, self.out, wait_for_user=wait_for_user),
                                     [(790, 410, 520), (700, 300, 400)], hold_s=5, record=False, simulated=True,
                                     guards=asking)
        self.assertEqual(len(asked), 2)
        self.assertTrue(asked[0].startswith("guard: pressure off its set point: ") and asked[0].endswith("press Enter to go on, or cancel the job"))
        given = pressures_set(run)
        self.assertEqual(given[1], [410.0, 25.0, 300.0, 300.0, 25.0, 25.0])    # step 1, rest, warm-up and step 2, rest twice
        document = json.loads((self.out / "steps.json").read_text())
        self.assertEqual([s["name"] for s in document["steps"]], ["step 1 (interrupted)", "step 2 (interrupted)"])
        self.assertEqual([(p["step"], p["check"], p["action"]) for p in document["pauses"]],
                         [(1, "pressure", ["pause_and_ask"]), (2, "pressure", ["pause_and_ask"])])
        self.assertEqual(document["pauses"][1]["ended"], "not confirmed in time")


class CorrectionTests(unittest.TestCase):
    def test_ipa_puts_every_channel_on_the_ipa_table_unless_the_rig_has_its_own_ipa_profile(self):
        bare = SimpleNamespace(rig=lambda: {})
        ipa = rig_corrections(bare, table="IPA")
        for prefix in ("oil_l", "cells_m", "beads_m"):
            self.assertEqual((ipa[f"{prefix}_calibration"], ipa[f"{prefix}_scale"], ipa[f"{prefix}_offset"],
                              ipa[f"{prefix}_quadratic"]), ("IPA", 1.0, 0.0, 0.0))
        own = SimpleNamespace(rig=lambda: {"profiles": [
            {"id": "ipa_rig_m", "name": "IPA rig", "liquid": "ipa", "unit": "M", "calibration": "IPA", "scale": 1.08}]})
        ipa = rig_corrections(own, table="IPA")
        self.assertEqual((ipa["oil_l_scale"], ipa["cells_m_scale"], ipa["beads_m_scale"]), (1.0, 1.08, 1.08))
        usual = rig_corrections(bare)
        self.assertEqual((usual["oil_l_calibration"], usual["cells_m_calibration"]), ("IPA", "H2O"))
        with self.assertRaises(ValueError):
            rig_corrections(bare, table="H2O")


class PieceTests(unittest.TestCase):
    def test_a_paused_budget_counts_nothing_and_resumes_as_it_was(self):
        budget = Budget({"oil": 10.0, "m1": 5.0, "m2": 5.0})
        source = object()
        budget.update(source, {0: 0.0, 1: 0.0, 2: 0.0})
        with budget.paused():
            self.assertEqual(budget.update(source, {0: 50.0, 1: 50.0, 2: 0.0}), [])
        self.assertFalse(budget.on_hold)
        budget.update(source, {0: 52.0, 1: 50.0, 2: 0.0})
        self.assertEqual(budget.used["oil"], 2.0)

    def test_the_rate_is_the_train_speed_over_its_spacing(self):
        self.assertAlmostEqual(rate_hz([10.0, 60.0, 110.0], [20.0, 70.0, 120.0], 1000.0), 200.0)
        self.assertIsNone(rate_hz([10.0], [20.0], 0.0))


def settings_sent(run):
    """Each set_channel_* call as (kind, channel, value), in order."""
    sent = []
    for call in run.call_args_list:
        if call.args[1] == "set_channel_pressure":
            sent.append(("p", call.args[2]["channel_index"], call.args[2]["channel_pressure_mbar"]))
        elif call.args[1] == "set_channel_flow":
            sent.append(("f", call.args[2]["channel_index"], call.args[2]["channel_flow_ul_min"]))
    return sent


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = AdmetHome(tmp.name).ensure()
        self.service = Admet(home=home.root)
        self.out = Path(tmp.name)
        self.asked = []

    def wait_for_user(self, message, timeout_s=None, *, answer=False):
        self.asked.append(message)
        if "STOP" in message:
            time.sleep(0.2)
        return True

    def setup_session(self, **given):
        options = dict(camera=False, reference_s=1.0, mean_s=0.5, settle_s=1.0, simulated=True) | given
        return rig_commands.session_setup(Context(self.service, self.out, wait_for_user=self.wait_for_user), **options)

    def test_a_rest_pressure_below_zero_is_held_at_0_mbar_not_refused(self):
        self.assertEqual(rig_commands._not_below_zero([-0.4, 25.0, -2.0], "rest"), [0.0, 25.0, 0.0])
        with mock.patch.object(rig_commands, "_reference",
                               lambda context, *a: ({"pressures": [550.0, 270.0, 297.0], "flows": [300.0, 40.0, 40.0],
                                                     "settled": True}, [-0.3, 24.0, -1.2])):
            result = self.setup_session(correct=lambda measured, reference: None)
        self.assertEqual(result["rest"]["measured"], [0.0, 24.0, 0.0])
        self.assertEqual(result["rest"]["final"], [0.0, 24.0, 0.0])
        self.assertEqual(SessionStore.of(self.service).latest()["rest_final"], [0.0, 24.0, 0.0])

    def test_primes_in_sequence_then_reference_and_zero_flow_rest_corrected_by_hand(self):
        with mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            result = self.setup_session(correct=lambda measured, reference: [30.0, 20.0, 35.0])
        sent = settings_sent(run)
        prime_1 = [("p", 1, 0.0), ("p", 2, 0.0), ("f", 0, 100.0), ("p", 0, 0.0),
                   ("p", 0, 0.0), ("p", 2, 0.0), ("f", 1, 50.0), ("p", 1, 0.0),
                   ("p", 0, 0.0), ("p", 1, 0.0), ("f", 2, 50.0), ("p", 2, 0.0)]
        self.assertEqual(sent[:12], prime_1)
        self.assertEqual(sent[12:24], [("f", c, v) for _k, c, v in prime_1])         # held at zero flow instead
        self.assertEqual(sent[24:], [("f", 0, 300.0), ("f", 1, 40.0), ("f", 2, 40.0), ("f", 0, 0.0), ("f", 1, 0.0),
                                     ("f", 2, 0.0), ("p", 0, 30.0), ("p", 1, 20.0), ("p", 2, 35.0)])
        self.assertEqual([m.split(" at ")[0] for m in self.asked if "START" in m],
                         ["press Enter to START priming L", "press Enter to START priming M1",
                          "press Enter to START priming M2"] * 2)
        self.assertIn("attach the tubing to the chip, then press Enter", self.asked)
        for records in (result["prime_1"], result["prime_2"]):
            self.assertEqual([r["channel"] for r in records], ["L", "M1", "M2"])
            self.assertTrue(all(r["seconds"] >= 0.2 and r["mean_pressure_mbar"] is not None for r in records))
        self.assertEqual(result["reference"]["flows"], [300.0, 40.0, 40.0])
        self.assertEqual(len(result["reference"]["pressures"]), 3)
        self.assertEqual(len(result["rest"]["measured"]), 3)
        store = SessionStore.of(self.service)
        saved = store.latest()
        self.assertEqual((saved["id"], saved["state"], saved["job_id"]), (result["id"], "done", self.out.name))
        self.assertEqual(saved["rest_final"], [30.0, 20.0, 35.0])
        self.assertEqual(saved["reference_pressures"], result["reference"]["pressures"])
        self.assertEqual([r["channel"] for r in saved["prime2"]], ["L", "M1", "M2"])
        self.assertTrue(saved["details"]["rest"]["edited"])
        self.assertEqual(store.path, self.service.home.database)
        self.assertIn(saved["id"], session_words())                       # a session's id is a word of its own list
        self.assertNotIn("session", self.service.rig())
        self.assertEqual(rig_commands.session_rest(self.service), (30.0, 20.0, 35.0))
        self.assertEqual(json.loads((self.out / "setup.json").read_text())["rest"]["final"], [30.0, 20.0, 35.0])
        self.assertFalse(self.service.state()["fluidics"])

    def test_the_camera_is_checked_again_after_the_reference_and_before_the_rest_by_hand(self):
        events = []
        placed = iter([({"offset_x": 160, "offset_y": 192}, {"microns_per_pixel": 2.0}),
                       ({"offset_x": 176, "offset_y": 224}, {"microns_per_pixel": 2.1})])

        def place(context, sensor_s, roi_s, width_um, *, again=False):
            events.append(("camera", again))
            return next(placed)

        def correct(measured, reference):
            events.append(("rest", None))
            return measured

        measure = rig_commands._reference

        def reference(*given):
            events.append(("reference", None))
            return measure(*given)

        with mock.patch.object(rig_commands, "_place_camera", place), \
                mock.patch.object(rig_commands, "_reference", reference):
            result = self.setup_session(camera=True, correct=correct)
        self.assertEqual(events, [("camera", False), ("reference", None), ("camera", True), ("rest", None)])
        self.assertEqual([p["phase"] for p in result["phases"]], list(range(1, 10)))
        self.assertIn("camera check", result["phases"][6]["what"])
        saved = SessionStore.of(self.service).latest()
        self.assertEqual((saved["camera"], saved["optics"]), ({"offset_x": 176, "offset_y": 224}, {"microns_per_pixel": 2.1}))
        self.assertEqual(saved["details"]["camera_first"], {"offset_x": 160, "offset_y": 192})
        self.assertEqual(saved["details"]["optics_first"], {"microns_per_pixel": 2.0})

        events.clear()
        with mock.patch.object(rig_commands, "_place_camera", place):
            placed = iter([({"offset_x": 1, "offset_y": 2}, None)])
            result = self.setup_session(camera=True, camera_check=False, correct=correct)
        self.assertEqual(events, [("camera", False), ("rest", None)])
        self.assertNotIn("camera_first", result)
        events.clear()
        with mock.patch.object(rig_commands, "_place_camera", place):
            result = self.setup_session(correct=correct)
        self.assertEqual(events, [("rest", None)])
        self.assertIsNone(result["camera"])

    def test_the_second_camera_check_starts_at_the_saved_region_and_shows_the_sensor_only_without_walls(self):
        self.service.update_rig(camera={"camera_offset_x": 160, "camera_offset_y": 192, "camera_exposure_us": 59})
        context = Context(self.service, self.out)
        for walls, sensor_shown in (((20.0, 60.0), []), (None, [1])):
            shown, opened = [], []
            with mock.patch.object(rig_commands, "_open_camera", lambda service, method, size, at: opened.append((size, at))), \
                    mock.patch.object(rig_commands, "_close_camera", lambda service: None), \
                    mock.patch.object(rig_commands, "_move_region", lambda service, x, y, size=rig_commands.ROI: None), \
                    mock.patch.object(rig_commands, "_walls_seen", lambda context, frames: walls), \
                    mock.patch.object(rig_commands, "_sensor_window", lambda *a: shown.append(1)), \
                    mock.patch.object(rig_commands, "_region_window",
                                      lambda context, title, frames, service, at, limits, width_um, seconds:
                                      (at[0] + 16, at[1] - 32, (20.0, 60.0))):
                camera, optics = rig_commands._place_camera(context, 1.0, 1.0, 125.0, again=True)
            self.assertEqual(opened, [(rig_commands.ROI, (160, 192) if walls else (176, 160))])
            self.assertEqual(shown, sensor_shown)
            self.assertEqual(optics["microns_per_pixel"], 3.125)
            saved = self.service.rig()["camera"]
            self.assertEqual((saved["camera_offset_x"], saved["camera_offset_y"], saved["camera_exposure_us"]),
                             (camera["offset_x"], camera["offset_y"], 59))
        self.assertEqual((camera["offset_x"], camera["offset_y"]), (192, 128))

    def test_the_rest_and_the_liquid_typed_in_the_console_or_kept_as_measured_and_prefilled(self):
        typed = iter(["37, 25", "31,21,36", "5000,1000", "5000,1000,1000"])
        asked = []

        def wait_for_user(message, timeout_s=None, answer=False):
            asked.append(message)
            return next(typed)

        context = Context(self.service, self.out, wait_for_user=wait_for_user)
        liquid = [4000.0, 700.0, 700.0]
        with mock.patch.object(rig_commands, "REST_WINDOW", "raise SystemExit('no display')"):
            self.assertEqual(rig_commands._correct_rest(context, [1.0, 2.0, 3.0], [9.0, 9.0, 9.0], liquid, None, 5),
                             ([31.0, 21.0, 36.0], [5000.0, 1000.0, 1000.0]))
        self.assertEqual([m.split(":")[0] for m in asked], ["rest pressures"] * 2 + ["liquid in the reservoirs"] * 2)
        self.assertIn("just Enter to keep 4000.0   700.0   700.0", asked[2])
        self.assertEqual(rig_commands._correct_rest(context, [1.0, 2.0, 3.0], [9.0, 9.0, 9.0], liquid,
                                                    lambda measured, reference: None, 5), ([1.0, 2.0, 3.0], liquid))
        self.assertEqual(rig_commands._correct_rest(context, [1.0, 2.0, 3.0], [9.0, 9.0, 9.0], liquid,
                                                    lambda measured, reference: {"rest": [2.0, 2.0, 2.0], "budget": [1, 2, 3]}, 5),
                         ([2.0, 2.0, 2.0], [1.0, 2.0, 3.0]))
        with self.assertRaisesRegex(ValueError, "none below 0"):
            rig_commands._correct_rest(context, [1.0, 2.0, 3.0], [9.0, 9.0, 9.0], liquid,
                                       lambda measured, reference: {"rest": None, "budget": [-1, 2, 3]}, 5)

    def test_the_liquid_in_the_reservoirs_goes_to_the_session_and_resets_the_kernel_s_budget(self):
        budget = Budget({"oil": 4000.0, "m1": 700.0, "m2": 700.0})
        source = object()
        budget.update(source, {0: 0.0, 1: 0.0, 2: 0.0})
        budget.update(source, {0: 12.0, 1: 3.0, 2: 0.0})
        context = Context(self.service, self.out, budget=budget, wait_for_user=self.wait_for_user)

        def correct(measured, reference):
            return {"rest": [30.0, 20.0, 35.0], "budget": [5000.0, 1000.0, 900.0]}

        result = rig_commands.session_setup(context, camera=False, reference_s=1.0, mean_s=0.5, settle_s=1.0,
                                            simulated=True, correct=correct)
        self.assertEqual(result["budget"], [5000.0, 1000.0, 900.0])
        saved = SessionStore.of(self.service).latest()
        self.assertEqual((saved["details"]["budget"], saved["rest_final"]), ([5000.0, 1000.0, 900.0], [30.0, 20.0, 35.0]))
        self.assertEqual((budget.limits, budget.used, budget.source),
                         ({"oil": 5000.0, "m1": 1000.0, "m2": 900.0}, {"oil": 0.0, "m1": 0.0, "m2": 0.0}, f"session {saved['id']}"))
        self.assertEqual(json.loads((self.out / "setup.json").read_text())["budget"], [5000.0, 1000.0, 900.0])

        window = ('import json, sys; names, measured, reference, liquid = json.loads(sys.argv[1]); '
                  'print(json.dumps({"values": measured, "budget": [v * 2 for v in liquid]}))')
        with mock.patch.object(rig_commands, "REST_WINDOW", window):                 # the window, prefilled with --budget
            result = rig_commands.session_setup(context, camera=False, reference_s=1.0, mean_s=0.5, settle_s=1.0,
                                                simulated=True, budget=(600.0, 100.0, 100.0))
        self.assertEqual((result["budget"], budget.limits), ([1200.0, 200.0, 200.0], {"oil": 1200.0, "m1": 200.0, "m2": 200.0}))
        self.assertEqual(budget.source, f"session {result['id']}")
        self.assertEqual(rig_commands._prefilled_budget(context, None), [1200.0, 200.0, 200.0])   # the kernel's limits
        self.assertEqual(rig_commands._prefilled_budget(Context(self.service, self.out), None), [4000.0, 700.0, 700.0])
        with self.assertRaisesRegex(ValueError, "three values"):
            rig_commands._prefilled_budget(context, (1.0, 2.0))

    def test_an_error_mid_setup_ends_at_zero_flow_then_rest_or_0_mbar_and_releases(self):
        def broken(measured, reference):
            raise RuntimeError("the window broke")

        with mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            with self.assertRaisesRegex(RuntimeError, "window broke"):
                self.setup_session(correct=broken)
        sent = settings_sent(run)
        measured = [v for kind, _c, v in sent[-3:]]
        self.assertEqual(sent[-6:-3], [("f", 0, 0.0), ("f", 1, 0.0), ("f", 2, 0.0)])
        self.assertEqual([kind for kind, _c, _v in sent[-3:]], ["p", "p", "p"])
        self.assertEqual(len(measured), 3)
        store = SessionStore.of(self.service)
        self.assertIsNone(store.latest())
        self.assertEqual((store.list()[0]["state"], store.list()[0]["notes"]), ("failed", "RuntimeError: the window broke"))
        self.assertEqual(rig_commands.session_rest(self.service), REST)
        self.assertFalse(self.service.state()["fluidics"])

        def cancel_at_attach(message, timeout_s=None, *, answer=False):
            if "attach" in message:
                raise Cancelled("cancelled")
            return True

        released = []
        with mock.patch.object(rig_commands, "release_at_zero", lambda service: released.append(1) or [0.0] * 3), \
                mock.patch.object(self.service, "run", wraps=self.service.run) as run:
            with self.assertRaises(Cancelled):
                rig_commands.session_setup(Context(self.service, self.out, wait_for_user=cancel_at_attach),
                                           camera=False, simulated=True)
        self.assertEqual(settings_sent(run)[-3:], [("f", 0, 0.0), ("f", 1, 0.0), ("f", 2, 0.0)])
        self.assertEqual(released, [1])
        self.assertFalse(self.service.state()["fluidics"])
        self.assertEqual([found["state"] for found in store.list()], ["cancelled", "failed"])
        self.assertIsNone(store.latest())

    def test_stepped_rests_at_the_session_and_a_step_a_is_its_reference(self):
        with self.assertRaisesRegex(ValueError, "no session"):
            rig_commands.stepped(Context(self.service, self.out), ["A"], record=False, simulated=True)
        store = SessionStore.of(self.service)
        store.add(state="done", reference_pressures=[500.0, 300.0, 350.0], rest_final=[30.0, 20.0, 35.0])
        store.add(state="failed", reference_pressures=[1.0, 1.0, 1.0], rest_final=[1.0, 1.0, 1.0])
        result = rig_commands.stepped(Context(self.service, self.out), ["A", (790, 410, 520)], hold_s=0.2,
                                      record=False, guards=False, simulated=True)
        self.assertEqual([step["pressure"] for step in result["steps"]], [[500.0, 300.0, 350.0], [790.0, 410.0, 520.0]])
        self.assertEqual(result["rest"]["target"], [30.0, 20.0, 35.0])
        with self.assertRaisesRegex(ValueError, "reference"):
            rig_commands.stepped(Context(self.service, self.out), ["A"], mode="flow", record=False, simulated=True)
        with mock.patch.object(rig_commands, "stepped", return_value={}) as run:
            rig_commands.bind(Context(self.service, self.out)).reference(hold_s=30)
        self.assertEqual(run.call_args.args[1:], (["A"],))
        self.assertEqual((run.call_args.kwargs["mode"], run.call_args.kwargs["hold_s"]), ("pressure", 30))


class CameraPauseTests(unittest.TestCase):
    def test_the_region_window_left_to_run_out_raises_when_it_must_be_accepted(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = Admet(home=AdmetHome(tmp.name).ensure().root)
        windows = []
        with mock.patch.object(rig_commands, "_open_camera", lambda *a, **k: None), \
                mock.patch.object(rig_commands, "_close_camera", lambda service: None), \
                mock.patch.object(rig_commands, "_move_region", lambda *a, **k: None), \
                mock.patch.object(rig_commands, "_walls_seen", lambda context, frames: (20.0, 60.0)), \
                mock.patch.object(rig_commands, "_region_window", lambda *a: windows.append(1) or (0, 0, (20.0, 60.0))):
            with self.assertRaisesRegex(TimeoutError, "not accepted"):
                rig_commands._place_camera(Context(service, Path(tmp.name)), 0.0, 0.0, 125.0, again=True,
                                           must_accept=True)
            self.assertNotIn("optics", service.rig())
            camera, optics = rig_commands._place_camera(Context(service, Path(tmp.name)), 0.0, 0.0, 125.0, again=True)
            self.assertEqual(optics["wall_px"], [20.0, 60.0])
            self.assertEqual(windows, [1, 1])
            camera, optics = rig_commands._place_camera(Context(service, Path(tmp.name)), 0.0, 0.0, 125.0, again=True,
                                                        must_accept=True, ask=False)       # the camera found again
            self.assertEqual((windows, optics["wall_px"]), ([1, 1], [20.0, 60.0]))


class DriftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Admet(home=AdmetHome(tmp.name).ensure().root)
        self.out = Path(tmp.name)
        SessionStore.of(self.service).add(state="done", reference_pressures=[530.0, 270.0, 340.0],
                                          rest_final=[30.0, 20.0, 40.0], reference_flows=[300.0, 40.0, 40.0])
        self.asked = []
        self.enterContext(mock.patch.object(rig_commands, "WARMUP_S", 0.05))
        self.enterContext(quick_rest_check())

    def wait_for_user(self, message, timeout_s=None, *, answer=False):
        self.asked.append(message)
        return True

    def test_each_channel_s_drift_maps_the_steps_so_a_becomes_a_now(self):
        rest = (30.0, 20.0, 40.0)
        ratios = rig_commands.drift_ratios((530.0, 270.0, 340.0), [555.0, 257.5, 349.0], rest)
        self.assertEqual(ratios, [1.05, 0.95, 1.03])
        self.assertEqual(rig_commands.drift_steps([(530.0, 270.0, 340.0), (830.0, 420.0, 440.0)], ratios, rest),
                         [(555.0, 257.5, 349.0), (870.0, 400.0, 452.0)])
        self.assertEqual(rig_commands.drift_ratios((30.0, 270.0, 340.0), [40.0, 270.0, 340.0], rest), [1.0, 1.0, 1.0])

    def run_stepped(self, a_now, **given):
        sent = []
        read = {"pressures": a_now, "flows": [300.0, 40.0, 40.0]}
        with mock.patch.object(rig_commands, "readings", lambda service, seconds=1.0: read), \
                mock.patch.object(rig_commands, "set_pressures", lambda service, values: sent.append(("p", tuple(values)))), \
                mock.patch.object(rig_commands, "set_flows", lambda service, values: sent.append(("f", tuple(values)))):
            result = rig_commands.stepped(Context(self.service, self.out, wait_for_user=self.wait_for_user),
                                          ["A", (830, 420, 440)], hold_s=0.05, record=False, simulated=True, **given)
        return result, sent

    def test_a_pressure_run_starts_with_the_drift_check_and_runs_the_corrected_steps(self):
        result, sent = self.run_stepped([555.0, 257.5, 349.0])
        self.assertEqual(sent, [("p", (530.0, 270.0, 340.0)), ("f", (300.0, 40.0, 40.0)), ("p", (555.0, 257.5, 349.0)),
                                ("p", (870.0, 400.0, 452.0)), ("p", (30.0, 20.0, 40.0))])
        self.assertEqual(self.asked, [])
        drift = result["drift"]
        self.assertEqual((drift["a_now"], drift["ratios"], drift["paused"]), ([555.0, 257.5, 349.0], [1.05, 0.95, 1.03], False))
        self.assertEqual(drift["steps_corrected"], [[555.0, 257.5, 349.0], [870.0, 400.0, 452.0]])
        self.assertEqual([step["pressure"] for step in result["steps"]], [[555.0, 257.5, 349.0], [870.0, 400.0, 452.0]])
        document = json.loads((self.out / "steps.json").read_text())
        self.assertEqual(document["drift"][0]["ratios"], [1.05, 0.95, 1.03])
        self.assertEqual([s["values"] for s in document["steps"]], [[555.0, 257.5, 349.0], [870.0, 400.0, 452.0]])

    def test_a_drift_over_10_percent_rests_the_chip_and_asks_at_the_rig(self):
        result, sent = self.run_stepped([590.0, 270.0, 340.0])                       # oil 12 % up
        self.assertEqual(sent[2], ("p", (30.0, 20.0, 40.0)))                        # rest while it asks
        self.assertEqual(len(self.asked), 1)
        self.assertIn("12.0 %", self.asked[0])
        self.assertTrue(result["drift"]["paused"])
        self.assertEqual(result["steps"][0]["pressure"], [590.0, 270.0, 340.0])

        self.wait_for_user = lambda message, timeout_s=None, answer=False: False    # not confirmed in time
        with self.assertRaisesRegex(rig_commands.RunStopped, "not confirmed"):
            self.run_stepped([590.0, 270.0, 340.0])
        self.assertFalse(self.service.state()["fluidics"])

    def test_no_guards_skips_the_drift_check_and_the_guard_worker(self):
        result, sent = self.run_stepped([590.0, 270.0, 340.0], guards=False)
        self.assertEqual(sent, [("p", (530.0, 270.0, 340.0)), ("p", (830.0, 420.0, 440.0)), ("p", (30.0, 20.0, 40.0))])
        self.assertNotIn("drift", result)
        self.assertNotIn("guard_events", result)

        watched, recorded = [], []

        def run(engine, action, settings=None):
            recorded.append(action)
            return SimpleNamespace(metadata={})

        class Worker:
            def __init__(self, context, checks, **given):
                watched.append(("guard", tuple(c.field for c in checks), given["record"]))
                self.events = []

            def __getattr__(self, name):
                return lambda *a, **k: {"settled": True, "hold": 0.0}.get(name)

        for given in (False, True, {"walls": 12.0, "cv": False}):
            with mock.patch.multiple(rig_commands, LEAD_S=0.05, TAIL_S=0.05), \
                    mock.patch.object(rig_commands, "_open_camera", lambda *a, **k: None), \
                    mock.patch.object(rig_commands, "_close_camera", lambda service: None), \
                    mock.patch.object(rig_commands, "_drift_check", lambda context, steps, *a: watched.append("drift") or (steps, None)), \
                    mock.patch.object(rig_commands, "Guard", Worker), \
                    mock.patch.object(self.service, "do"), mock.patch.object(self.service, "run", run), \
                    mock.patch.object(rig_commands, "rest_check", return_value={}):
                rig_commands.stepped(Context(self.service, self.out), [(1, 2, 3)], hold_s=0.05, guards=given)
            if given is False:
                self.assertEqual(watched, [])
            else:
                fields = tuple(c.field for c in guards.CHECKS if given is True or c.field != "cv")
                self.assertEqual(watched, [("guard", fields, True), "drift"])
            watched.clear()
        self.assertEqual(recorded.count("start_recording"), 3)
        with self.assertRaisesRegex(ValueError, "no guard check 'wall'"):
            rig_commands.stepped(Context(self.service, self.out), [(1, 2, 3)], record=False, guards={"wall": 1})


class ReleaseTests(unittest.TestCase):
    def test_the_fluidics_are_released_only_once_every_channel_reads_under_5_mbar(self):
        from unittest import mock

        from admet import rig_commands

        reads = iter([[900.0, 400.0, 300.0], [120.0, 40.0, 30.0], [3.0, 1.0, 0.5]])
        sent = []
        with mock.patch.object(rig_commands, "set_pressures", lambda service, values: sent.append(values)), \
                mock.patch.object(rig_commands, "readings", lambda service, seconds=1.0: {"pressures": next(reads)}), \
                mock.patch.object(rig_commands.time, "sleep", lambda s: None):
            pressures = rig_commands.release_at_zero(object(), timeout_s=60)
        self.assertEqual(sent, [(0.0, 0.0, 0.0)])
        self.assertEqual(pressures, [3.0, 1.0, 0.5])





class RestWindowTests(unittest.TestCase):
    """The rest window runs in a process of its own: Tk inside the agent, torn down from another
    thread, aborted the whole agent ("Tcl_AsyncDelete: async handler deleted by the wrong thread")."""

    def window(self, script):
        return mock.patch.object(rig_commands, "REST_WINDOW", script)

    LIQUID = [4000.0, 700.0, 700.0]

    def test_the_values_come_back_from_the_windows_own_process_and_tk_never_loads_here(self):
        import sys

        with self.window('import json, sys; print(json.dumps({"values": [36.5, 21, 24], "budget": [5000, 1000, 1000]}))'):
            answer = rig_commands._rest_window([35.0, 20.0, 25.0], [550.0, 276.0, 296.0], self.LIQUID, 10, lambda: None)
        self.assertEqual(answer, {"rest": [36.5, 21.0, 24.0], "budget": [5000.0, 1000.0, 1000.0]})
        self.assertNotIn("tkinter", sys.modules)
        echo = 'import json, sys; print(json.dumps({"values": json.loads(sys.argv[1])[3], "budget": None}))'
        with self.window(echo):                                                       # the liquid reaches the window
            answer = rig_commands._rest_window([35.0, 20.0, 25.0], [550.0, 276.0, 296.0], self.LIQUID, 10, lambda: None)
        self.assertEqual(answer, {"rest": self.LIQUID, "budget": None})
        self.assertIn("liquid in the reservoirs", rig_commands.REST_WINDOW)

    def test_cancel_kills_the_window_and_a_broken_window_falls_back_to_typing(self):
        from admet.agent import Cancelled

        calls = []

        def check():
            calls.append(1)
            if len(calls) > 2:
                raise Cancelled("cancelled")

        with self.window("import time; time.sleep(30)"), self.assertRaises(Cancelled):
            rig_commands._rest_window([35.0, 20.0, 25.0], [550.0, 276.0, 296.0], self.LIQUID, 60, check)
        with self.window("raise SystemExit('no display')"), self.assertRaises(rig_commands._NoWindow):
            rig_commands._rest_window([35.0, 20.0, 25.0], [550.0, 276.0, 296.0], self.LIQUID, 10, lambda: None)
        with self.window('import json; print(json.dumps({"values": None, "budget": None}))'):
            self.assertIsNone(rig_commands._rest_window([35.0, 20.0, 25.0], [550.0, 276.0, 296.0], self.LIQUID, 10,
                                                        lambda: None))


if __name__ == "__main__":
    unittest.main()
