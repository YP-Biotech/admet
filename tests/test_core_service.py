"""Core owns the home, and engines are told where to write.

The property being pinned down is that data cannot land outside the home's data
folder by accident: an action that writes gets its paths from core, and what it
produced is listed afterwards.
"""

import tempfile
import time
import unittest
from pathlib import Path

from admet.core import rundb
from admet.core.engine import ActionSpec
from admet.core.run import RunJob, RunResult
from admet.core.service import Admet


class RecordingEngine:
    """An engine that writes only where it is told, which is the contract."""

    id = "acquisition"
    name = "Fake acquisition"
    actions = (
        ActionSpec("noop", "Does nothing", "diagnostics"),
        ActionSpec(
            "start_recording",
            "Start Recording",
            "recording",
            params=("recording_label",),
            outputs=("video", "timeline"),
        ),
        ActionSpec("stop_recording", "Stop Recording", "recording", artifact="control_recording"),
    )

    def __init__(self):
        self.settings = _EmptySchema()
        self.jobs: list[RunJob] = []

    def observation(self) -> dict:
        """Part of the engine contract core reads when it records context."""
        return {"connection": {"fluidics": True, "simulated": True}, "channels": []}

    def run(self, job: RunJob) -> RunResult:
        self.jobs.append(job)
        if job.action == "start_recording":
            for name, path in job.outputs.items():
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                if name == "timeline":                       # the timeline goes into the run's database
                    rundb.write_timeline(path, [{"elapsed_s": "0", "pressure_0_mbar": "1"}], 1, 1)
                else:
                    Path(path).write_text("data", encoding="utf-8")
            return RunResult(job.id, self.id, job.action)
        if job.action == "stop_recording":
            started = self.jobs[0]
            return RunResult(
                job.id,
                self.id,
                job.action,
                metadata={
                    "recording": {
                        "recording_id": started.metadata["recording_id"],
                        "video_path": str(started.outputs["video"]),
                        "timeline": str(started.outputs["timeline"]),
                    }
                },
            )
        return RunResult(job.id, self.id, job.action)


class _EmptySchema:
    params = ()


def _admet(tmp: str) -> tuple[Admet, RecordingEngine]:
    admet = Admet(home=tmp)
    engine = RecordingEngine()
    admet._engines["acquisition"] = engine
    return admet, engine


class HomeTests(unittest.TestCase):
    def test_a_recording_closed_by_emergency_stop_is_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.do("connect_fluidics", {"simulated": True})
            self.addCleanup(admet.do, "disconnect_fluidics")
            admet.do("start_recording", {"recording_label": "estop"})
            time.sleep(0.3)

            admet.do("emergency_stop")

            on_disk = list(admet.home.root.rglob("*.db"))
            [run] = admet.runs.list()
            self.assertEqual((run["kind"], run["state"]), ("recording", "completed"))
            record = rundb.read_record(Path(run["directory"]) / "run.db")      # sealed in its folder
            self.assertEqual(record["recording"]["timeline"], "run.db")
            self.assertEqual([r["recording_id"] for r in record["recordings"]], [f"{run['run_id']}-1"])
            self.assertEqual(sorted(path.relative_to(admet.home.root).as_posix() for path in on_disk),
                             ["admet.db", f"runs/{run['run_id']}/run.db"])       # every run, and this one sealed

    def test_a_second_service_on_the_same_home_finds_the_data_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.do("connect_fluidics", {"simulated": True})
            self.addCleanup(admet.do, "disconnect_fluidics")
            admet.do("start_recording", {"recording_label": "kept"})
            time.sleep(0.3)
            admet.do("stop_recording")
            [run] = admet.runs.list()
            record_path = Path(run["directory"]) / "run.db"
            before = rundb.read_record(record_path)

            reopened = Admet(home=tmp)

            self.assertEqual(rundb.read_record(record_path), before)
            self.assertEqual(len(reopened.runs.list()), 1)
            for part in Path(tmp).glob("admet.db*"):
                part.unlink()                                                  # the index lost: the folders remain

            rebuilt = Admet(home=tmp)

            self.assertEqual([entry["run_id"] for entry in rebuilt.runs.list()], [run["run_id"]])
            self.assertEqual(rebuilt.runs.open(run["run_id"]).read(), before)
            self.assertEqual(rundb.timeline_rows(rebuilt.runs.open(run["run_id"]).ref), rundb.timeline_rows(record_path))

    def test_the_home_is_made_with_its_rooms_and_described(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=Path(tmp) / "h")

            described = admet.describe_home()

            self.assertEqual(described["home"], str(Path(tmp) / "h"))
            for room in ("runs", "jobs", "logs"):
                self.assertTrue((Path(tmp) / "h" / room).is_dir())
            self.assertEqual((described["database"], described["runs"], described["rig"]),
                             (str(Path(tmp) / "h" / "admet.db"), str(Path(tmp) / "h" / "runs"), {}))
            self.assertEqual(list(admet.home.runs_dir.iterdir()), [])              # nothing until a run


class PathOwnershipTests(unittest.TestCase):
    def test_core_hands_the_engine_its_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, engine = _admet(tmp)

            admet.run("acquisition", "start_recording", {"recording_label": "set01"})

            job = engine.jobs[-1]
            self.assertEqual(set(job.outputs), {"video", "timeline"})
            self.assertTrue(str(job.outputs["video"]).startswith(str(admet.home.runs_dir)))
            database, run_id = rundb.locate(job.outputs["timeline"])             # the run in admet.db
            self.assertEqual((database, run_id), (admet.home.database, job.metadata["run_id"]))
            self.assertEqual(job.metadata["recording_id"], f"{run_id}-1")       # the run's first segment
            self.assertEqual(Path(job.outputs["video"]).name, f"{run_id}-1.avi")
            self.assertEqual(admet.runs.open(run_id).read()["name"], "set01")

    def test_an_action_that_writes_nothing_is_given_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, engine = _admet(tmp)

            admet.run("acquisition", "noop")

            self.assertEqual(engine.jobs[-1].outputs, {})

    def test_the_engine_is_told_which_home_it_works_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, engine = _admet(tmp)

            admet.run("acquisition", "noop")

            self.assertEqual(engine.jobs[-1].metadata["home"], str(admet.home.root))
            self.assertEqual(engine.jobs[-1].metadata["workdir"], str(admet.home.runs_dir))


class AdaptiveVolumeTests(unittest.TestCase):
    """On the simulator, adaptive dosing lands closer to the target than integral."""

    def dose(self, admet, mode, target=3.0):
        engine = admet.engine("acquisition")
        before = engine.latest_snapshot().volumes_ul[1]
        doses = engine.tails.describe(1)["error_doses"]
        admet.do("run_steps", {"steps": [{
            "name": f"{mode} dose", "sensor_setpoints": {"1": 67.0}, "trigger_type": "volume",
            "trigger_params": {"sensor_index": 1, "target_volume_ul": target, "mode": mode},
            "on_complete": "zero"}], "tick_s": 0.05})
        deadline = time.monotonic() + 12
        while engine.tails.describe(1)["error_doses"] == doses:      # stopped and settled
            self.assertLess(time.monotonic(), deadline, "the dose never settled")
            time.sleep(0.05)
        return engine.latest_snapshot().volumes_ul[1] - before

    def test_adaptive_dosing_removes_the_tail_overshoot(self):
        admet = Admet()
        admet.do("connect_fluidics", {"simulated": True})
        admet.do("apply_corrections")
        self.addCleanup(admet.do, "disconnect_fluidics")
        time.sleep(0.5)

        integral = self.dose(admet, "integral") - 3.0     # also teaches the tail
        adaptive = self.dose(admet, "adaptive") - 3.0

        # Fluigent's simulator runs in real time: the tail after the stop is ~0.8 s x 67 uL/min
        # here, less on a slower machine (0.43 uL on the CI runner), always well over 0.3.
        self.assertGreater(integral, 0.3)
        self.assertLess(abs(adaptive), 0.25)
        self.assertLess(abs(adaptive), abs(integral) / 2)

        engine = admet.engine("acquisition")
        cells = engine.channel_tails()[1]
        self.assertIsNotNone(cells["tail_s"])
        self.assertEqual(cells["error_doses"], 2)        # each dose's error is kept per channel
        self.assertAlmostEqual(cells["error_last_pct"], adaptive / 3.0 * 100, delta=2)
        admet.do("apply_corrections")                     # new corrections: learn again
        cleared = engine.channel_tails()[1]
        self.assertIsNone(cleared["tail_s"])
        self.assertEqual(cleared["error_doses"], 0)


class ManualStopTests(unittest.TestCase):
    """A command set by hand can end by itself: after a volume or a time, or at a reading."""

    def setUp(self):
        self.admet = Admet()
        self.admet.do("connect_fluidics", {"simulated": True})
        self.admet.do("apply_corrections")
        self.addCleanup(self.admet.do, "disconnect_fluidics")
        self.engine = self.admet.engine("acquisition")
        time.sleep(0.5)

    def command(self, action, settings):
        # The path the desktop's channel manager uses.
        return self.admet.run("acquisition", action, settings)

    def wait_stopped(self, channel, limit_s=10):
        deadline = time.monotonic() + limit_s
        while not self.engine.manual_stop_status(channel).startswith("stopped"):
            self.assertLess(time.monotonic(), deadline, self.engine.manual_stop_status(channel))
            time.sleep(0.05)

    def test_volume_stop_doses_and_teaches_the_tail(self):
        before = self.engine.latest_snapshot().volumes_ul[1]
        self.command("set_channel_flow", {"channel_index": 1, "channel_flow_ul_min": 67.0,
                                           "channel_stop_after": "volume", "channel_stop_value": 3.0})
        self.wait_stopped(1)
        deadline = time.monotonic() + 10
        while self.engine.tails.describe(1)["error_doses"] == 0:   # settled; the tail was measured
            self.assertLess(time.monotonic(), deadline, "the tail never settled")
            time.sleep(0.05)
        delivered = self.engine.latest_snapshot().volumes_ul[1] - before

        channel = self.engine.channel_manager.channels[1]
        self.assertEqual((channel.mode, channel.active_setpoint), ("flow", 0.0))   # a flow command ends at flow 0
        self.assertEqual(self.engine.tails.describe(1)["tail_samples"], 1)   # learned like a protocol step
        self.assertAlmostEqual(delivered, 3.0, delta=1.0)

    def test_time_stop(self):
        started = time.monotonic()
        self.command("set_channel_flow", {"channel_index": 2, "channel_flow_ul_min": 20.0,
                                           "channel_stop_after": "time", "channel_stop_value": 0.6})
        self.wait_stopped(2)
        self.assertGreaterEqual(time.monotonic() - started, 0.55)
        channel = self.engine.channel_manager.channels[2]
        self.assertEqual((channel.mode, channel.active_setpoint), ("flow", 0.0))

    def test_pressure_threshold_stop(self):
        self.command("set_channel_pressure", {"channel_index": 1, "channel_pressure_mbar": 80.0,
                                               "channel_stop_after": "pressure_above", "channel_stop_value": 40.0})
        self.wait_stopped(1)
        channel = self.engine.channel_manager.channels[1]
        self.assertEqual((channel.mode, channel.pressure_setpoint), ("pressure", 0.0))   # a pressure command ends at 0 mbar

    def test_a_new_command_cancels_the_rule(self):
        self.command("set_channel_flow", {"channel_index": 1, "channel_flow_ul_min": 20.0,
                                           "channel_stop_after": "time", "channel_stop_value": 0.5})
        self.command("set_channel_flow", {"channel_index": 1, "channel_flow_ul_min": 30.0})
        time.sleep(1.0)
        self.assertEqual(self.engine.manual_stop_status(1), "")
        self.assertEqual(self.engine.channel_manager.channels[1].mode, "flow")
        with self.assertRaises(Exception):
            self.command("set_channel_flow", {"channel_index": 1, "channel_flow_ul_min": 20.0,
                                               "channel_stop_after": "volume", "channel_stop_value": 0})
        self.command("stop_channel", {"channel_index": 1})


class FluidicsOnlyRecordingTests(unittest.TestCase):
    """System validation must not need a camera pointed at the chip."""

    def _recorded(self, tmp):
        admet = Admet(home=tmp)
        admet.do("connect_fluidics", {"simulated": True})
        admet.do("apply_corrections", {"oil_l_scale": 1.07})
        started = admet.do("start_recording", {"recording_label": "oilcap"})
        time.sleep(0.5)
        admet.do("stop_recording")
        admet.do("disconnect_fluidics")
        return admet, started

    def test_observation_names_the_csv_being_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.do("connect_fluidics", {"simulated": True})
            self.addCleanup(admet.do, "disconnect_fluidics")
            started = admet.do("start_recording", {"recording_label": "observed"})
            recording = admet.do("observe", {})["recording"]
            admet.do("stop_recording")

            self.assertTrue(recording["active"])
            self.assertEqual(recording["timeline"], started["timeline_path"])

    def test_two_stops_at_once_close_one_recording(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.do("connect_fluidics", {"simulated": True})
            self.addCleanup(admet.do, "disconnect_fluidics")
            admet.do("start_recording", {"recording_label": "twice"})
            engine = admet.engine("acquisition")
            results = []
            stoppers = [threading.Thread(target=lambda: results.append(engine.stop_recording())) for _ in range(2)]
            for stopper in stoppers:
                stopper.start()
            for stopper in stoppers:
                stopper.join(timeout=5)

            self.assertEqual(sorted(bool(result.get("recording")) for result in results), [False, True])
            self.assertFalse(engine.recording_active)

    def test_a_recording_starts_with_no_camera_connected(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, started = self._recorded(tmp)

            self.assertFalse(admet.state()["camera"])
            self.assertTrue(started["timeline_path"])

    def test_the_csv_path_is_known_as_soon_as_it_starts(self):
        # The operator needs somewhere to look while the run is going, not
        # after it has finished.
        with tempfile.TemporaryDirectory() as tmp:
            _admet_service, started = self._recorded(tmp)

            self.assertTrue(rundb.locate(started["timeline_path"])[0].is_file())

    def test_the_fluidics_log_has_rows_in_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            _admet_service, started = self._recorded(tmp)

            self.assertGreater(len(rundb.timeline_rows(started["timeline_path"])), 0)

    def test_no_video_is_claimed_that_was_never_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, _started = self._recorded(tmp)

            [run] = admet.runs.list()
            recorded = rundb.read_record(Path(run["directory"]) / "run.db")["recording"]

            self.assertEqual([p for p in admet.home.runs_dir.rglob("*.avi")], [])
            self.assertEqual(recorded["video_path"], "")
            self.assertEqual(recorded["timeline"], "run.db")

    def test_what_was_true_during_the_run_is_kept_with_it(self):
        # Flows measured under different correction factors are not comparable,
        # and a measurement without its channel mapping is not reproducible.
        with tempfile.TemporaryDirectory() as tmp:
            admet, _started = self._recorded(tmp)

            [run] = admet.runs.list()
            context = rundb.read_record(Path(run["directory"]) / "run.db")["recording"]["context"]

            self.assertEqual(context["corrections"]["oil_l_scale"], 1.07)
            self.assertEqual(context["channels"][0]["label"], "Oil L")
            self.assertIsNotNone(context["channels"][0]["pressure_max_mbar"])
            self.assertTrue(context["software_version"])
            self.assertTrue(context["connection"]["simulated"])


class RegistrationTests(unittest.TestCase):
    def test_what_an_action_produced_ends_up_in_the_runs_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, _engine = _admet(tmp)

            admet.run("acquisition", "start_recording", {"recording_label": "set01"})
            admet.run("acquisition", "stop_recording")

            [run] = admet.runs.list()
            recording = rundb.read_record(Path(run["directory"]) / "run.db")["recording"]
            self.assertEqual(recording["timeline"], "run.db")
            self.assertEqual(recording["video_path"], f"{recording['recording_id']}.avi")
            self.assertEqual(recording["recording_id"], f"{run['run_id']}-1")
            self.assertTrue((Path(run["directory"]) / recording["video_path"]).is_file())

    def test_the_registration_survives_a_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, _engine = _admet(tmp)
            admet.run("acquisition", "start_recording", {"recording_label": "set01"})
            admet.run("acquisition", "stop_recording")

            reopened = Admet(home=tmp)

            self.assertEqual(len(reopened.runs.list()), 1)

    def test_an_action_with_nothing_to_leave_behind_registers_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet, _engine = _admet(tmp)

            admet.run("acquisition", "noop")

            self.assertEqual(admet.runs.list(), [])


class PhantomFileTests(unittest.TestCase):
    def test_a_recording_without_a_camera_claims_no_video(self):
        # Both paths are allocated whether or not a camera is attached. A manifest
        # that lists a file which was never written is worse than one that omits
        # it, because everything downstream believes it.
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.run("acquisition", "connect_fluidics", {"simulated": True, "start_polling": True})
            admet.run("acquisition", "start_recording", {"recording_label": "csvonly"})
            time.sleep(0.6)
            admet.run("acquisition", "stop_recording")
            time.sleep(0.3)
            admet.run("acquisition", "disconnect_fluidics")

            [run] = admet.runs.list()
            recording = rundb.read_record(Path(run["directory"]) / "run.db")["recording"]
            self.assertEqual(recording["video_path"], "")
            self.assertTrue((Path(run["directory"]) / recording["timeline"]).is_file())


class RoutingTests(unittest.TestCase):
    def test_an_unknown_engine_names_the_ones_there_are(self):
        with self.assertRaises(LookupError) as caught:
            Admet().engine("nonsense")

        self.assertIn("acquisition", str(caught.exception))

    def test_describe_reports_what_an_action_writes(self):
        admet = Admet()
        admet._engines["acquisition"] = RecordingEngine()

        described = {action["id"]: action for action in admet.describe("acquisition")["actions"]}

        self.assertEqual(described["start_recording"]["outputs"], ["video", "timeline"])
        self.assertEqual(described["stop_recording"]["artifact"], "control_recording")


class RealEngineTests(unittest.TestCase):
    """The same contract, against the acquisition engine itself, simulated."""

    def test_a_simulated_recording_lands_in_the_data_folder_and_is_registered(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.run("acquisition", "connect_fluidics", {"simulated": True, "start_polling": True})

            admet.run("acquisition", "start_recording", {"recording_label": "set01"})
            time.sleep(0.6)
            admet.run("acquisition", "stop_recording")
            time.sleep(0.3)

            written = [path for path in admet.home.root.rglob("*.db") if path.is_file()]
            self.assertTrue(written, "the fluidics log should be inside the home")
            self.assertEqual(sorted(path.relative_to(admet.home.root).parts[0] for path in written),
                             ["admet.db", "runs"])                       # every run, and the run sealed in its folder
            self.assertEqual(len(admet.runs.list()), 1)
            admet.run("acquisition", "disconnect_fluidics")


if __name__ == "__main__":
    unittest.main()


class AnalysisTests(unittest.TestCase):
    """The analysis side goes through core the same way acquisition does."""

    def _video(self, directory: Path) -> Path:
        # A file with a video suffix is enough: nothing here decodes it.
        path = directory / "sample.avi"
        path.write_bytes(b"not really a video")
        return path

    def test_something_to_analyse_is_registered(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)

            added = admet.do("add_source", {"path": str(self._video(Path(tmp)))})

            self.assertEqual(added["engine"], "opencv")
            self.assertEqual(added["role"], "analysis_video")
            self.assertEqual([entry["engine"] for entry in admet.registry.sources()], ["opencv"])
            self.assertEqual(admet.registry.path, admet.home.analyze_dir / "registry.json")

    def test_the_engine_is_inferred_from_what_was_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            images = Path(tmp) / "frames"
            images.mkdir()

            video = admet.do("add_source", {"path": str(self._video(Path(tmp)))})
            directory = admet.do("add_source", {"path": str(images)})

            self.assertEqual(video["engine"], "opencv")
            self.assertEqual(directory["engine"], "cellpose")

    def test_adding_something_that_is_not_there_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)

            with self.assertRaises(Exception) as caught:
                admet.do("add_source", {"path": f"{tmp}/nothing.avi"})

            self.assertIn("does not exist", str(caught.exception))

    def test_analysing_with_nothing_to_analyse_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)

            with self.assertRaises(Exception) as caught:
                admet.do("run_analysis", {})

            self.assertIn("nothing to analyse", str(caught.exception))

    def test_sources_lists_what_was_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            admet = Admet(home=tmp)
            admet.do("add_source", {"path": str(self._video(Path(tmp))), "sample_id": "run01"})

            listed = admet.do("list_sources", {})["sources"]

            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["sample_id"], "run01")
            self.assertEqual(listed[0]["engine"], "opencv")
