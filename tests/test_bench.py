"""admet bench: each check passes on a sound run and fails, named, on the fault it is for."""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from admet.core import bench

START = datetime(2026, 12, 1, 10, 0, 0)


def run(levels=(50.0, 100.0), step_s=4.0, *, gap=None, stuck=None, long_step=0.0, state="completed", noise=0.3):
    """A record and timeline as the engine writes them, with one fault put in when asked."""
    profile = bench.FluidicsProfile(levels=levels, step_s=step_s)
    def stamp(t):
        return (START + timedelta(seconds=t)).isoformat(timespec="milliseconds")

    events, rows, t0 = [], [], 0.0
    for index, level in enumerate(levels):
        length = step_s + (long_step if index == 0 else 0.0)
        events.append({"step_index": index, "outcome": "running", "at": stamp(t0), "confirmation_message": ""})
        events.append({"step_index": index, "outcome": "completed", "at": stamp(t0 + length)})
        t = t0 + (0.1 if index else 0.0)              # one reading a tenth of a second, none twice at a step's edge
        while t <= t0 + length:
            if not (gap and gap[0] <= t < gap[1]):
                rise = min(1.0, (t - t0) / 0.5)
                row = {"timestamp": stamp(t)}
                for c in profile.channels:
                    value = level * rise + noise * ((-1) ** int(t * 10))
                    row[f"pressure_{c}_mbar"] = str(level * 0.6 if stuck == c else value)
                rows.append(row)
            t = round(t + 0.1, 3)
        t0 += length
    return {"state": state, "events": events}, rows, profile


def failed(checks):
    return [c.name for c in checks if not c.passed]


class FluidicsCheckTests(unittest.TestCase):
    def test_a_sound_run_passes_every_check(self):
        record, rows, profile = run()
        checks = bench.fluidics_checks(record, rows, profile)
        self.assertEqual(failed(checks), [])
        self.assertEqual(len(checks), 2 + 4 * 2)          # ran, gaps, then length, settles, accuracy, steadiness a step

    def test_each_fault_fails_its_own_check(self):
        record, rows, profile = run(gap=(5.0, 6.0))
        self.assertEqual(failed(bench.fluidics_checks(record, rows, profile)), ["telemetry gaps"])
        record, rows, profile = run(stuck=1)
        self.assertEqual(set(failed(bench.fluidics_checks(record, rows, profile))),
                         {"step 1: settles", "step 1: accuracy", "step 2: settles", "step 2: accuracy"})
        record, rows, profile = run(long_step=1.0)
        self.assertEqual(failed(bench.fluidics_checks(record, rows, profile)), ["step 1: length"])
        record, rows, profile = run(noise=5.0)
        self.assertIn("step 2: steadiness", failed(bench.fluidics_checks(record, rows, profile)))
        record, rows, profile = run(state="failed")
        self.assertEqual(failed(bench.fluidics_checks(record, rows, profile)), ["protocol ran to the end"])

    def test_the_profile_is_a_protocol_the_engine_takes(self):
        from admet.workflows.json_protocol import normalize

        document = bench.FluidicsProfile(mode="flow", levels=(20, 40)).document()
        steps = normalize(document)["steps"]
        self.assertEqual([s["sensor_setpoints"] for s in steps], [{"0": 20, "1": 20, "2": 20}, {"0": 40, "1": 40, "2": 40}])
        self.assertEqual([s["on_complete"] for s in steps], ["hold", "zero"])


class SimulatedRigTests(unittest.TestCase):
    def test_the_fluidics_bench_runs_on_the_simulated_rig_and_leaves_no_run_behind(self):
        from admet.core.home import AdmetHome
        from admet.core.service import Admet

        with tempfile.TemporaryDirectory() as tmp:
            home = AdmetHome(tmp).ensure()
            root = bench.bench_home(home)
            try:
                checks, run_id = bench.run_fluidics(Admet(home=root), bench.FluidicsProfile(levels=(50.0,), step_s=2.0),
                                                    simulated=True)
            finally:
                import shutil

                shutil.rmtree(root, ignore_errors=True)
            self.assertEqual(failed(checks), [])
            self.assertFalse((Path(tmp) / "data" / "control.db").exists())      # the real home holds no bench run
            report = bench.Report(checks=checks)
            saved = report.save(Path(tmp) / "bench")
            self.assertTrue(saved.is_file() and report.passed)


class CommandTests(unittest.TestCase):
    def test_targets_default_to_all_and_camera_bench_is_gone(self):
        from admet.app import build_parser

        from admet.app import main

        parser = build_parser()
        self.assertEqual(parser.parse_args(["bench"]).targets, [])                       # all
        self.assertEqual(parser.parse_args(["bench", "fluidics", "--simulated"]).targets, ["fluidics"])
        self.assertEqual(main(["bench", "pumps", "--yes"]), 2)
        with self.assertRaises(SystemExit):
            parser.parse_args(["camera-bench"])


if __name__ == "__main__":
    unittest.main()
