"""Built-in rig commands: stepped runs that always end at rest, IPA corrections, the Mac client's one-line jobs."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from admet import rig_commands
from admet.agent import Budget, Cancelled
from admet.core.home import AdmetHome
from admet.core.service import Admet
from admet.rig_commands import REST, Context, rate_hz, rig_corrections


def load_client():
    path = Path(__file__).resolve().parent.parent / "tools" / "rig.py"
    spec = importlib.util.spec_from_file_location("rig_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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

    def test_the_client_turns_each_command_into_a_one_line_job(self):
        client = load_client()

        def script(*argv):
            return client.command_script(client.parser().parse_args(list(argv)))

        self.assertEqual(script("stepped", "--pressures", "790,410,520;790,360,470"),
                         "RESULT = rig.stepped(steps=[(790.0, 410.0, 520.0), (790.0, 360.0, 470.0)], mode='pressure', "
                         "hold_s=10.0, qc_method='caps', label='stepped')\n")
        self.assertEqual(script("stepped", "--flows", "300,40,40", "--hold", "30", "--method", "outline", "--no-record"),
                         "RESULT = rig.stepped(steps=[(300.0, 40.0, 40.0)], mode='flow', hold_s=30.0, "
                         "qc_method='outline', label='stepped', record=False)\n")
        self.assertEqual(script("wash"), "RESULT = rig.wash(ipa_flows=(300.0, 80.0, 80.0), ipa_s=60.0, "
                                         "dry_pressures=(2000.0, 2000.0, 2000.0), dry_s=120.0)\n")
        self.assertEqual(script("setup", "--minutes", "2"), "RESULT = rig.setup(minutes=2.0, qc_method='caps')\n")
        with self.assertRaisesRegex(ValueError, "three values"):
            script("stepped", "--pressures", "790,410")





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


if __name__ == "__main__":
    unittest.main()
