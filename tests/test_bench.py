"""admet bench: each check passes on a sound run and fails, named, on the fault it is for."""

import shutil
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


def sync_run(tmp, *, fps=4000.0, video=True, qc_rows=10, sealed=True, steps=2, step_s=5.0):
    """A sync set's record, timeline and folder as the engine leaves them, with a fault when asked."""
    folder = Path(tmp)
    if sealed:
        (folder / "run.db").write_bytes(b"")
    def stamp(t):
        return (START + timedelta(seconds=t)).isoformat(timespec="milliseconds")

    events, videos, rows = [], [], []
    for i in range(steps):
        a = i * step_s
        events += [{"step_index": i, "outcome": "running", "at": stamp(a), "confirmation_message": ""},
                   {"step_index": i, "outcome": "completed", "at": stamp(a + step_s)}]
        videos.append({"step": i + 1, "recording_id": f"rec{i}", "video_path": f"rec{i}.avi", "encoded": True,
                       "frames_recorded": int(fps * step_s), "duration_s": step_s, "acquisition_fps": fps})
        rows += [{"timestamp": stamp(a + k * 0.5), "recording_id": f"rec{i}", "state": "STABLE"} for k in range(qc_rows)]
    rows += [{"timestamp": stamp(k * 0.1), "pressure_0_mbar": "50"} for k in range(int(steps * step_s * 10) + 1)]
    if video:
        for v in videos:
            (folder / v["video_path"]).write_bytes(b"x")
    return {"state": "completed", "events": events, "artifacts": {"videos": videos}}, rows, folder


class SyncCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = bench.SyncProfile(steps=2, step_s=5.0)

    def check(self, **fault):
        record, rows, folder = sync_run(self.tmp.name, **fault)
        return bench.sync_checks(record, rows, folder, self.profile, 4000.0)

    def test_a_sound_set_passes_and_each_fault_fails_its_own_check(self):
        self.assertEqual(failed(self.check()), [])
        for sub in Path(self.tmp.name).iterdir():
            sub.unlink()
        self.assertEqual(failed(self.check(fps=3900.0)), ["step 1: frames delivered", "step 2: frames delivered"])
        for sub in Path(self.tmp.name).iterdir():
            sub.unlink()
        self.assertEqual(failed(self.check(video=False)), ["step 1: video on disk", "step 2: video on disk"])
        for sub in Path(self.tmp.name).iterdir():
            sub.unlink()
        self.assertEqual(failed(self.check(qc_rows=1)), ["step 1: live QC", "step 2: live QC"])
        for sub in Path(self.tmp.name).iterdir():
            sub.unlink()
        self.assertEqual(failed(self.check(sealed=False)), ["run sealed into its folder"])

    def test_a_rig_without_the_video_encoder_is_refused_at_once(self):
        from unittest.mock import patch

        with patch("admet.core.bench.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "ffmpeg"):
                bench.connect_rig(object(), simulated=True, camera_settings={}, model_fps=4000.0)

    def test_a_soak_by_sets_counts_them_and_memory_that_cannot_be_read_fails(self):
        sound = [bench.Check("sync", "frames", "ok", "x", True)]
        checks = {c.name: c for c in bench.soak_checks([sound] * 5, [(0.0, 5, 50.0)] * 5, 900.0, 600.0, 5)}
        self.assertTrue(checks["sets run"].passed)                         # five sets, however long they took
        self.assertEqual(checks["sets run"].limit, "5 sets")
        self.assertEqual((checks["memory growth"].value, checks["memory growth"].passed), ("not measured", False))
        self.assertFalse(bench.soak_checks([sound] * 4, [(1.0, 5, 50.0)] * 4, 900.0, 600.0, 5)[0].passed)

    def test_this_programs_memory_is_read(self):
        self.assertGreater(bench.process_memory_mb(), 0)

    def test_a_soak_condenses_its_sets_and_watches_memory(self):
        sound = [bench.Check("sync", "frames", "ok", "x", True)]
        bad = [bench.Check("sync", "frames", "3900 fps", "≥ 3980 fps", False)]
        samples = [(100.0, 5, 50.0), (110.0, 5, 49.0), (500.0, 5, 48.0)]
        checks = {c.name: c for c in bench.soak_checks([sound, bad, sound], samples, 60.0, 61.0)}
        self.assertFalse(checks["frames"].passed)
        self.assertEqual((checks["frames"].value, checks["frames"].detail), ("2/3 sets", "set 2: 3900 fps, limit ≥ 3980 fps"))
        self.assertFalse(checks["memory growth"].passed)                  # +390 MB from set 2 on
        self.assertTrue(checks["sets run"].passed and checks["thread growth"].passed)


class ModelPylonTests(unittest.TestCase):
    def test_the_camera_class_runs_the_modelled_camera_with_its_numbers_and_times(self):
        from admet.engines.acquisition.camera.camera import Camera
        from admet.engines.acquisition.camera.model import ModelCamera
        from admet.engines.acquisition.camera.model_pylon import model_pylon

        camera = Camera(pylon_module=model_pylon(ModelCamera(2000.0, 320, 60)))
        self.assertEqual(camera.preflight().camera_count, 1)
        self.assertTrue(camera.open(0))
        camera.start_grabbing(latest_only=False)
        grabbed = [camera.grab(50) for _ in range(5)]
        camera.stop_grabbing()
        numbers = [g[2] for g in grabbed if g]
        self.assertEqual(numbers, list(range(numbers[0], numbers[0] + len(numbers))))
        self.assertEqual(camera.get_parameter("ResultingFrameRate", value_only=True)["value"], 2000.0)


@unittest.skipUnless(shutil.which("ffmpeg"), "the step videos are encoded with ffmpeg")
class SyncOnSimulatedRigTests(unittest.TestCase):
    def test_a_short_sync_set_passes_on_the_modelled_camera_and_simulated_fluigent(self):
        from admet.core.service import Admet

        with tempfile.TemporaryDirectory() as tmp:
            service = Admet(home=tmp)
            profile = bench.SyncProfile(steps=1, step_s=2.0)
            try:
                fps = bench.connect_rig(service, simulated=True, camera_settings={}, model_fps=4000.0)
                record, rows, folder = bench.run_set(service, profile)
            finally:
                bench.disconnect_rig(service)
            self.assertEqual(failed(bench.sync_checks(record, rows, folder, profile, fps)), [])
