import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from admet.core import rundb
from admet.core.run import RunJob
from admet.ui.backend import DesktopBackend
from admet.workflows.json_protocol import loads, template_documents


def definition(duration=0.15):
    return {
        "name": "desktop_test",
        "steps": [{
            "sensor_setpoints": {"0": 10, "1": 5, "2": 5},
            "trigger_type": "time", "trigger_params": {"duration_s": duration},
            "confirm_message": "Confirm physical Oil L / Cells M1 / Beads M2 mapping",
            "on_complete": "zero",
        }],
    }


class DesktopBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = DesktopBackend(simulated=True, home=self.tmp.name)
        self.addCleanup(self.backend.shutdown)

    def connect(self):
        self.backend.call("connect_fluidics")
        self.backend.call("apply_corrections")

    def test_calibration_is_kept_with_the_rig(self):
        saved = {"cells_m": {"profile": "water_m", "dead_volume_ul": 85.0}}
        self.backend.save_calibration(saved)

        reopened = DesktopBackend(simulated=True, home=self.tmp.name)
        self.addCleanup(reopened.shutdown)
        self.assertEqual(reopened.calibration, saved)

    def test_liquids_and_profiles_are_kept_with_the_rig(self):
        liquid = self.backend.add_liquid("dSurf", 1.61, 1.24)
        profile = self.backend.add_profile(name="L dSurf", liquid=liquid["id"], unit="L", calibration="IPA",
                                           scale=0.739, square=0.0127)

        reopened = DesktopBackend(simulated=True, home=self.tmp.name)
        self.addCleanup(reopened.shutdown)
        self.assertEqual((reopened.liquids, reopened.profiles), ([liquid], [profile]))
        self.assertEqual(profile["cube"], 0.0)
        self.assertEqual(self.backend.add_liquid("dSurf", 1.6)["id"], "dsurf_2")
        self.assertEqual(self.backend.add_liquid("Water", 0.993)["id"], "water_2")   # a default is called water

    def test_rig_entries_are_edited_and_removed_but_not_while_in_use(self):
        liquid = self.backend.add_liquid("New liquid", 1.0, 1.0)
        edited = self.backend.update_liquid(liquid["id"], name="Buffer", density=1.02)
        self.assertEqual((edited["id"], edited["name"], edited["density"]), (liquid["id"], "Buffer", 1.02))
        with self.assertRaises(ValueError):
            self.backend.update_liquid(liquid["id"], density=0)

        profile = self.backend.add_profile(name="M1 buffer", liquid=liquid["id"], unit="M", calibration="H2O", scale=1)
        with self.assertRaisesRegex(ValueError, "Choose a liquid"):
            self.backend.add_profile(name="x", liquid="unknown", unit="M", calibration="H2O", scale=1)
        with self.assertRaisesRegex(ValueError, "uses this liquid"):
            self.backend.remove_liquid(liquid["id"])
        self.backend.save_calibration({"cells_m": {"profile": profile["id"]}})
        with self.assertRaisesRegex(ValueError, "in use"):
            self.backend.update_profile(profile["id"], unit="L")    # Cells M is an M channel
        with self.assertRaisesRegex(ValueError, "A channel uses"):
            self.backend.remove_profile(profile["id"])

        self.backend.save_calibration({"cells_m": {"profile": "water_m"}})
        self.backend.remove_profile(profile["id"])
        self.backend.remove_liquid(liquid["id"])
        self.assertEqual((self.backend.liquids, self.backend.profiles), ([], []))
        with self.assertRaises(ValueError):
            self.backend.remove_profile("water_m")                 # defaults are not the rig's own

    def test_preflight_save_replaces_the_checkup_and_keeps_the_other_settings(self):
        from admet.core.home import AdmetHome

        self.backend.save_calibration({"cells_m": {"profile": "water_m", "dead_volume_ul": 85.0}})
        self.backend.save_checkup({"flow_checks": []})
        checkup = {"conditions": {"flows_ul_min": {"oil": 20}}}
        self.backend.save_checkup(checkup)
        saved = AdmetHome(self.tmp.name).rig()
        self.assertEqual(saved["calibration"], {"cells_m": {"profile": "water_m", "dead_volume_ul": 85.0}})
        self.assertEqual(saved["qt_checkup"], checkup)

    def test_corrected_range_is_refreshed_before_planning_scout_base_15(self):
        from admet.workflows.json_protocol import template_documents

        self.backend.call("connect_fluidics")
        # The simulated M units are single-table (H2O); a scale alone widens their range.
        self.backend.call("apply_corrections", {"cells_m_calibration": "H2O", "cells_m_scale": 2.25})
        reported = self.backend.engine.sdk.get_sensor_channels_info()[1].smax
        cached = self.backend.engine.hardware.state.sensor_channels[1].smax
        self.assertEqual(cached, reported)
        self.assertGreaterEqual(cached, 135)
        doc = template_documents()["flow_stability_scout"]
        doc["parameter_values"]["oil_base_flow"] = 15
        with patch.object(self.backend.engine.sdk, "get_sensor_channels_info", side_effect=AssertionError("planning read SDK")):
            plan = self.backend.preview("scout", doc)
        self.assertEqual(max(s["flow_setpoints_ul_min"].get("1", 0) for s in plan["steps"]), 135)
        doc["parameter_values"]["oil_base_flow"] = reported
        with self.assertRaisesRegex(ValueError, "Step .*target .*exceeds detected range maximum"):
            self.backend.preview("scout", doc)

    def test_failed_range_refresh_does_not_leave_old_range_available(self):
        self.connect()
        with patch.object(self.backend.engine.sdk, "get_sensor_channels_info", side_effect=RuntimeError("SDK unavailable")):
            with self.assertRaisesRegex(RuntimeError, "SDK unavailable"):
                self.backend.call("apply_corrections")
        self.assertTrue(all(s.smax is None for s in self.backend.engine.hardware.state.sensor_channels))

    def plan(self, document=None):
        return self.backend.call("plan_protocol", {
            "operation_id": "run_json_protocol", "settings": {"protocol": document or definition()},
        })

    def wait_completed(self, plan_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            plan = self.backend.call("planned_protocols", {"plan_id": plan_id})["plans"][0]
            if plan["state"] == "completed":
                return plan
            time.sleep(0.01)
        self.fail(f"Protocol did not finish: {plan}")

    def test_standalone_json_plan_gate_execute_archive_and_reopen(self):
        self.connect()
        saved = self.backend.call("save_protocol", {"protocol": definition()})
        plan = self.backend.plan_file(saved["path"])
        observed = self.backend.call("observe")
        self.assertFalse(observed["recording"]["active"])
        self.assertEqual(observed["protocol"]["state"], "idle")
        self.assertEqual({c["mode"] for c in observed["channels"]}, {"off"})
        result = self.backend.call("control_protocol", {
            "action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1,
        })
        self.assertEqual(result["yield"]["reason"], "confirmation_required")
        observed = self.backend.call("observe")
        self.assertTrue(all(c["requested_flow_ul_min"] in (None, 0) for c in observed["channels"]))
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 1})
        completed = self.wait_completed(plan["plan_id"])
        self.assertEqual(plan["digest"], completed["digest"])
        observed = self.backend.call("observe")
        self.assertFalse(observed["recording"]["active"])
        self.assertTrue(all(c["requested_flow_ul_min"] in (None, 0) for c in observed["channels"]))
        events = self.backend.call("protocol_events")["events"]
        self.assertEqual([e["sequence"] for e in events], sorted({e["sequence"] for e in events}))
        path = Path(self.backend.workdir) / "runs" / completed["run_id"]
        summary = rundb.read_record(path / "run.db")
        self.assertEqual(summary["state"], "completed")
        self.assertTrue((path / summary["artifacts"]["timeline"]).is_file())
        with self.assertRaisesRegex(RuntimeError, "completed"):
            self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"]})
        self.backend.shutdown()
        reopened = DesktopBackend(simulated=True, home=self.tmp.name)
        self.addCleanup(reopened.shutdown)
        self.assertEqual(reopened.call("list_protocols")["protocols"][0]["name"], "desktop_test")
        self.assertEqual(reopened.call("planned_protocols")["plans"], [])
        self.assertEqual(len(reopened.service.runs.list()), 1)

    def test_typed_parameters_are_frozen_in_executed_run(self):
        from tests.test_protocol_parameters import typed_parameter_protocol
        from admet.workflows.json_protocol import normalize

        self.connect()
        document = normalize(typed_parameter_protocol())
        document["parameter_values"].update(oil="EvaGreen mix", filtered=False)
        document["steps"][0]["trigger_params"]["duration_s"] = 0.1
        plan = self.plan(document)
        document["parameter_values"].update(oil="different oil", filtered=True)
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 1})
        completed = self.wait_completed(plan["plan_id"])
        record = rundb.read_record(Path(self.backend.workdir) / "runs" / completed["run_id"] / "run.db")
        archived = record["normalized_settings"]["protocol"]
        self.assertEqual(archived["parameter_values"]["oil"], "EvaGreen mix")
        self.assertIs(archived["parameter_values"]["filtered"], False)
        self.assertEqual(archived["parameter_values"]["finish"], "zero")
        self.assertEqual(archived["parameter_values"]["offset"], -1)

    def test_an_experiment_row_collects_its_replicates_with_a_gate_before_each(self):
        from admet.core.experiments import Experiment

        self.connect()
        experiment = Experiment("K7Q", "sweep")
        run = experiment.add(stop_oil_ul=5)                                     # a 5 uL test aliquot per replicate
        plan = self.backend.preview("experiment_1", experiment.document(run), experiment.identity(run))
        observed = self.backend.call("observe")
        self.assertFalse(observed["recording"]["active"])
        self.assertEqual({c["mode"] for c in observed["channels"]}, {"off"})
        started = self.backend.call("control_protocol", {
            "action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1,
        })
        self.assertEqual(started["yield"]["reason"], "confirmation_required")
        deadline = time.monotonic() + 20
        running_targets_seen, gates = False, 0
        while time.monotonic() < deadline:
            observed = self.backend.call("observe")
            running_targets_seen |= [c["requested_flow_ul_min"] for c in observed["channels"]] == [300, 40, 40]
            if observed["protocol"]["confirmation_message"]:
                gates += 1
                self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 0.1})
            if self.backend.call("planned_protocols", {"plan_id": plan["plan_id"]})["plans"][0]["state"] == "completed":
                break
            time.sleep(0.05)
        else:
            self.fail("the simulated collections did not complete")
        self.assertTrue(running_targets_seen)
        self.assertEqual(gates, 3)                                              # one before each replicate
        completed = self.wait_completed(plan["plan_id"])
        self.assertFalse(self.backend.call("observe")["recording"]["active"])
        directory = Path(self.backend.workdir) / "runs" / completed["run_id"]
        summary = rundb.read_record(directory / "run.db")
        self.assertEqual((summary["run_code"], summary["experiment"]), ("K7Q-01", "sweep"))
        self.assertTrue((directory / summary["artifacts"]["timeline"]).is_file())
        events = self.backend.call("protocol_events", {"limit": 1000})["events"]
        for name in ("K7Q-01 rep01", "K7Q-01 rep02", "K7Q-01 rep03"):
            done = next(e for e in events if e["step_name"] == name and e["outcome"] == "completed")
            self.assertGreaterEqual(float(done["step_volumes"][0]), 5)

    def test_planning_never_invokes_engine_run(self):
        self.connect()
        with patch.object(self.backend.engine, "run", side_effect=AssertionError("hardware call")):
            plan = self.plan()
        self.assertEqual(plan["state"], "planned")

    def test_acquisition_mode_persists_and_a_record_step_needs_a_live_camera(self):
        self.assertEqual(self.backend.acquisition_mode, "fluidics_only")
        first = self.backend.preview("experiment_1", definition())
        self.assertFalse(first["camera_required"])
        self.backend.set_acquisition_mode("camera_fluidics")
        with self.assertRaises(LookupError):
            self.backend.call("planned_protocols", {"plan_id": first["plan_id"]})
        recorded = definition()
        recorded["steps"][0]["record"] = True
        plan = self.backend.preview("experiment_1", recorded)
        self.assertEqual(plan["recording"]["video_steps"], [1])
        self.assertEqual(plan["steps"][0]["record_s"], 100)
        self.assertIn("camera_live", plan["unmet_guards"])
        reopened = DesktopBackend(simulated=True, home=self.tmp.name)
        self.addCleanup(reopened.shutdown)
        self.assertEqual(reopened.acquisition_mode, "camera_fluidics")

    def camera_fake(self):
        import numpy as np
        from tests.test_control_engine import FakeCameraAcquisition, FakeVideoWriter

        self.connect()
        self.backend.engine._video_writer_factory = FakeVideoWriter
        camera = FakeCameraAcquisition()
        self.backend.engine._camera._acquisition = camera
        self.addCleanup(setattr, self.backend.engine._camera, "_acquisition", None)
        self.backend.engine._camera._on_frame(np.zeros((12, 16), dtype=np.uint8))
        return camera

    def test_a_record_step_archives_its_own_video_and_nothing_else_records(self):
        camera = self.camera_fake()
        writers = []
        from tests.test_control_engine import FakeVideoWriter

        def collecting_factory(*args):
            writer = FakeVideoWriter(*args)
            writers.append(writer)
            return writer

        self.backend.engine._video_writer_factory = collecting_factory
        recorded = definition(duration=1.0)
        recorded["steps"][0]["record"] = True
        plan = self.backend.preview("experiment_1", recorded)
        self.assertEqual(plan["unmet_guards"], [])
        with patch.object(camera, "is_alive", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "start Live"):
                self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"]})
        self.assertFalse(self.backend.engine.recording_active)
        plan = self.backend.preview("experiment_1", recorded, {"name": "oil 3", "condition": "oil"})
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
        self.assertFalse(camera.recording)                                  # waiting at the gate: no video
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 0.1})
        deadline = time.monotonic() + 3
        while not camera.recording and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(camera.recording)                                   # the record step is running
        completed = self.wait_completed(plan["plan_id"])
        self.assertFalse(camera.recording)
        run = Path(self.backend.workdir) / "runs" / completed["run_id"]
        summary = rundb.read_record(run / "run.db")
        videos = summary["artifacts"]["videos"]
        self.assertEqual([(v["step"], v["part"], v["stopped_by"]) for v in videos], [(1, 1, "completed")])
        self.assertTrue((run / videos[0]["video_path"]).is_file())           # the video sits in the run's folder
        self.assertTrue((run / summary["artifacts"]["timeline"]).is_file())
        self.assertEqual([p for p in Path(self.backend.workdir).rglob("*.avi") if "runs" not in p.parts], [])
        # The run's timeline, name and set are in the run's record and in the recording's own record.
        record = writers[-1].record
        self.assertEqual((record["timeline"], record["run_id"], record["tag"], record["condition"]),
                         ("run.db", completed["run_id"], "oil 3", "oil"))

    def test_a_camera_that_cannot_start_pauses_the_protocol_with_channels_at_zero(self):
        camera = self.camera_fake()
        recorded = definition(duration=5)
        recorded["steps"][0]["record"] = True
        plan = self.backend.preview("experiment_1", recorded)
        with patch.object(camera, "start_recording", return_value=False):
            self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
            self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 1})
            deadline = time.monotonic() + 3
            while self.backend.engine.pipeline_state != "paused" and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(self.backend.engine.pipeline_state, "paused")
        self.assertTrue(all(c.active_setpoint == 0 for c in self.backend.engine.channel_manager.channels))
        self.backend.call("control_protocol", {"action": "abort", "timeout_s": 1})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            aborted = self.backend.call("planned_protocols", {"plan_id": plan["plan_id"]})["plans"][0]
            if aborted["state"] == "failed":
                break
            time.sleep(0.01)
        summary = rundb.read_record(Path(self.backend.workdir) / "runs" / aborted["run_id"] / "run.db")
        self.assertEqual(summary["artifacts"]["videos"][0]["stopped_by"], "camera failed to start")

    def test_one_transient_preview_per_scope_and_run_id_only_on_execution(self):
        self.connect()
        first = self.backend.preview("experiment_1", definition())
        for _ in range(5):
            current = self.backend.preview("experiment_1", definition())
        self.assertEqual(len(self.backend.call("planned_protocols")["plans"]), 1)
        self.assertNotIn("run_id", current)
        self.assertFalse((Path(self.backend.workdir) / "plans").exists())
        self.assertEqual(list((Path(self.backend.workdir) / "runs").iterdir()), [])        # no run until executed
        with self.assertRaises(LookupError):
            self.backend.call("control_protocol", {"action": "execute", "plan_id": first["plan_id"]})
        result = self.backend.call("control_protocol", {
            "action": "execute", "plan_id": current["plan_id"], "timeout_s": 1})
        self.assertRegex(result["run_id"], r"^[a-z]+\d*$")                     # a word names the run
        self.assertNotEqual(result["run_id"], current["plan_id"])
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 1})
        completed = self.wait_completed(current["plan_id"])
        self.assertEqual(completed["run_id"], result["run_id"])
        self.assertTrue((Path(self.backend.workdir) / "runs" / result["run_id"] / "run.db").exists())

    def test_a_named_plan_tags_its_run_and_the_run_lists_carry_the_name_and_the_set(self):
        from admet.workflows.calculations import recorded_runs

        self.connect()
        plan = self.backend.preview("experiment_1", definition(), {"name": "  oil 3 ", "condition": " oil "})
        self.assertEqual((plan["tag"], plan["condition"]), ("oil 3", "oil"))
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 1})
        completed = self.wait_completed(plan["plan_id"])

        run = Path(self.backend.workdir) / "runs" / completed["run_id"]
        record = rundb.read_record(run / "run.db")
        self.assertEqual((record["tag"], record["condition"]), ("oil 3", "oil"))
        self.assertEqual(record["name"], "oil_3")                          # the record carries the name, not the folder
        self.assertEqual([(r["name"], r["condition"]) for r in recorded_runs(self.backend.workdir)], [("oil 3", "oil")])
        unnamed = self.backend.preview("experiment_1", definition())
        self.assertEqual((unnamed["tag"], unnamed["condition"]), ("", ""))      # unnamed: the protocol's name, no set
        self.assertEqual(self.backend.measurement_runs(), [])             # nothing to type in this one
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.backend.preview("experiment_1", {**definition(), "run": {"name": "oil 3"}})   # not the protocol's

    def test_density_completion_closes_recording_without_running_calculations(self):
        from tests.test_fluid_density import recorded_density

        document, csv_path, events_path, origin = recorded_density(self.backend.workdir)
        plan = self.plan(document)
        service = self.backend.service
        stored = service._protocol_plans[plan["plan_id"]]
        run = service.runs.begin(stored)
        stored["run_id"] = run.run_id
        run.update(events=[json.loads(line) for line in events_path.read_text().splitlines() if line.strip()])
        service._run_artifacts[plan["plan_id"]] = {
            "run": run, "recording": True,
            "artifacts": {"timeline": "run.db", "polling_origin_monotonic": origin},
        }
        stored["state"] = "completed"
        with patch.object(service, "do") as stop, patch(
            "admet.workflows.fluid_density.analyze_density_run", side_effect=AssertionError("automatic analysis"),
        ):
            service._finish_plan(stored)
        stop.assert_called_once_with("stop_recording")
        published = self.backend.call("planned_protocols", {"plan_id": plan["plan_id"]})["plans"][0]
        self.assertNotIn("analysis_result", published)
        summary = run.read()
        self.assertTrue(summary["artifacts"]["recording_closed"])
        self.assertEqual(summary["artifacts"]["polling_origin_monotonic"], origin)
        self.assertNotIn(plan["plan_id"], service._run_artifacts)

    def test_density_mocked_fast_run_uses_native_gates_and_rejects_short_recording(self):
        self.connect()
        channels = self.backend.engine.channel_manager
        channels.user_set_pressure(0, 13)
        channels.user_set_pressure(2, 17)
        plan = self.plan(template_documents()["density"])
        # Only the clock trigger is accelerated; device access remains simulated.
        from admet.engines.acquisition import triggers

        with patch.object(triggers.TimeTrigger, "check", return_value=True), patch.object(
            channels._sdk, "set_pressure", wraps=channels._sdk.set_pressure,
        ) as set_pressure:
            self.backend.call("control_protocol", {
                "action": "execute", "plan_id": plan["plan_id"], "timeout_s": 0.1,
            })
            gates, last_gate = [], None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                observed = self.backend.call("observe")
                protocol = observed["protocol"]
                if protocol["confirmation_message"] and protocol["step_index"] != last_gate:
                    last_gate = protocol["step_index"]
                    gates.append(last_gate)
                    self.assertEqual(observed["channels"][1]["requested_flow_ul_min"], 0)
                    self.assertEqual(observed["channels"][1]["mode"], "flow")
                    self.assertEqual([observed["channels"][i]["requested_pressure_mbar"] for i in (0, 2)], [13, 17])
                    self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 0.1})
                completed = self.backend.call("planned_protocols", {"plan_id": plan["plan_id"]})["plans"][0]
                if completed["state"] == "completed":
                    break
                time.sleep(0.01)
            else:
                self.fail("accelerated density run did not finish")
            set_pressure.assert_not_called()
        self.assertEqual(len(gates), 6)
        self.assertNotIn("analysis_result", completed)
        from admet.workflows.calculations import calculate_run

        directory = Path(self.backend.workdir) / "runs" / completed["run_id"]
        calculation = calculate_run(directory, "fluid_density")
        self.assertEqual(calculation["result"]["status"], "inconclusive")
        self.assertIsNone(calculation["result"]["density_g_ml"])
        observed = self.backend.call("observe")
        self.assertFalse(observed["recording"]["active"])
        self.assertEqual(observed["channels"][1]["requested_pressure_mbar"], 0)
        self.assertEqual([observed["channels"][i]["requested_pressure_mbar"] for i in (0, 2)], [13, 17])

    def test_stale_cancelled_and_direct_start_refused(self):
        self.connect()
        plan = self.plan()
        self.backend.call("apply_corrections", {"oil_l_scale": 2})
        with self.assertRaisesRegex(RuntimeError, "stale"):
            self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"]})
        plan = self.plan()
        self.backend.call("cancel_protocol_plan", {"plan_id": plan["plan_id"]})
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"]})
        with self.assertRaisesRegex(RuntimeError, "review"):
            self.backend.call("run_json_protocol", {"protocol": definition()})

    def test_simulation_fence_and_camera_nulls(self):
        self.backend.call("connect_fluidics", {"simulated": False})
        self.assertTrue(self.backend.engine.hardware.state.simulated)
        for action in ("connect_camera", "list_cameras"):
            with self.assertRaisesRegex(RuntimeError, "disabled in simulation"):
                self.backend.run(RunJob("test", "acquisition", action))
        observed = self.backend.call("observe")
        self.assertFalse(observed["camera"]["connected"])
        self.assertIsNone(observed["camera"]["model"])
        self.assertIsNone(observed["camera"]["measured_frame_rate_hz"])

    def test_mode_and_config_changes_are_refused_while_active(self):
        self.connect()
        plan = self.plan()
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
        with self.assertRaisesRegex(RuntimeError, "finish the active"):
            self.backend.set_acquisition_mode("camera_fluidics")
        with self.assertRaisesRegex(RuntimeError, "Finish or abort"):
            self.backend.call("apply_corrections")
        self.backend.call("control_protocol", {"action": "abort", "timeout_s": 1})

    def test_emergency_does_not_wait_for_command_lock(self):
        import threading

        self.connect()
        done = threading.Event()
        with self.backend.lock:
            worker = threading.Thread(target=lambda: (self.backend.emergency_stop(), done.set()))
            worker.start()
            self.assertTrue(done.wait(2))
        worker.join()
        self.assertEqual({c["mode"] for c in self.backend.call("observe")["channels"]}, {"off"})

    def test_pressure_plan_runs_and_finishes_zeroed(self):
        self.connect()
        document = definition()
        document["steps"][0].update(sensor_setpoints={}, pressure_setpoints={"0": 2000})
        plan = self.plan(document)
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 1})
        self.wait_completed(plan["plan_id"])
        observed = self.backend.call("observe")
        self.assertFalse(observed["recording"]["active"])
        self.assertTrue(all(c["requested_pressure_mbar"] in (None, 0) for c in observed["channels"]))

    def test_emergency_stops_a_protocol_and_leaves_nothing_set(self):
        self.connect()
        plan = self.plan(definition(10))
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1})
        self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 0.1})
        stopped = self.backend.emergency_stop()
        self.assertTrue(stopped["channels_zeroed"])
        observed = self.backend.call("observe")
        self.assertEqual({c["mode"] for c in observed["channels"]}, {"off"})
        self.assertFalse(observed["recording"]["active"])

    def test_shutdown_reports_cleanup_errors(self):
        with patch.object(self.backend.service, "run") as run:
            run.return_value = type("Result", (), {"metadata": {"cleanup_errors": ["disconnect failed"]}})()
            with self.assertRaisesRegex(RuntimeError, "disconnect failed"):
                self.backend.shutdown()

    def test_duplicate_json_keys_refused(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            loads('{"name":"one","name":"two"}')

    def test_camera_actions_run_on_the_engine_with_mocked_camera(self):
        from admet.engines.acquisition.camera import Camera
        from tests.test_camera_backend import FakePylon

        self.backend.simulated = False
        self.backend.engine.camera = Camera(FakePylon)
        self.backend.run(RunJob("refresh", "acquisition", "list_cameras"))
        self.backend.run(RunJob("connect", "acquisition", "connect_camera", {"camera_index": 0}))
        self.assertTrue(self.backend.engine.camera.connected)
        result = self.backend.run(RunJob(
            "settings", "acquisition", "set_camera_settings", {"camera_width": 512},
        ))
        self.assertIsNotNone(result.metadata)
        self.backend.run(RunJob("disconnect", "acquisition", "disconnect_camera"))
        self.assertFalse(self.backend.engine.camera.connected)

    def test_pause_skip_and_abort_zero_all_channels(self):
        self.connect()
        for action in ("pause", "skip", "abort"):
            with self.subTest(action=action):
                plan = self.plan(definition(10))
                self.backend.call("control_protocol", {
                    "action": "execute", "plan_id": plan["plan_id"], "timeout_s": 1,
                })
                self.backend.call("control_protocol", {"action": "confirm", "timeout_s": 0.1})
                self.backend.call("control_protocol", {"action": action, "timeout_s": 0.1})
                observation = self.backend.call("observe")
                for channel in observation["channels"]:
                    self.assertIn(channel["requested_flow_ul_min"], (0, None))
                    self.assertIn(channel["requested_pressure_mbar"], (0, None))
                if action == "pause":
                    self.backend.call("control_protocol", {"action": "abort", "timeout_s": 0.5})
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    state = self.backend.call("planned_protocols", {"plan_id": plan["plan_id"]})["plans"][0]["state"]
                    if state != "executing":
                        break
                    time.sleep(0.01)
                self.assertNotEqual(state, "executing")

    def test_manual_user_channel_controls_work_idle_and_during_protocol(self):
        self.connect()
        self.backend.call("set_channel_flow", {"channel_index": 0, "channel_flow_ul_min": 5})
        self.assertEqual(self.backend.engine.channel_manager.channels[0].active_setpoint, 5)
        document = {"name": "one_channel", "steps": [{
            "sensor_setpoints": {"1": 15}, "trigger_type": "time",
            "trigger_params": {"duration_s": 1}, "on_complete": "zero",
        }]}
        plan = self.plan(document)
        self.backend.call("control_protocol", {"action": "execute", "plan_id": plan["plan_id"], "timeout_s": 0.1})
        self.assertEqual(self.backend.engine.channel_manager.channels[1].owner, "pipeline")
        self.backend.call("set_channel_pressure", {"channel_index": 0, "channel_pressure_mbar": 17})
        self.assertEqual(self.backend.engine.channel_manager.channels[0].pressure_setpoint, 17)
        self.backend.run(RunJob("stop", "acquisition", "stop_channel", {"channel_index": 0}))
        stopped = self.backend.engine.channel_manager.channels[0]
        self.assertEqual((stopped.mode, stopped.pressure_setpoint), ("pressure", 0.0))   # stopped by pressure
        for action, payload in (
            ("set_channel_flow", {"channel_flow_ul_min": 4}),
            ("set_channel_pressure", {"channel_pressure_mbar": 12}), ("stop_channel", {}),
        ):
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, "controlled by the protocol"):
                self.backend.run(RunJob("manual", "acquisition", action, {"channel_index": 1, **payload}))
        self.assertEqual(self.backend.engine.channel_manager.channels[1].active_setpoint, 15)
        self.wait_completed(plan["plan_id"])
        self.backend.call("set_channel_flow", {"channel_index": 1, "channel_flow_ul_min": 7})
        self.assertEqual(self.backend.engine.channel_manager.channels[1].active_setpoint, 7)
        self.backend.emergency_stop()
        self.assertTrue(all(c.mode == "off" and c.active_setpoint == 0
                            for c in self.backend.engine.channel_manager.channels))

    def test_manual_controls_reject_invalid_targets_and_work_after_emergency_stop(self):
        with self.assertRaisesRegex(RuntimeError, "not connected"):
            self.backend.call("set_channel_flow", {"channel_index": 0, "channel_flow_ul_min": 5})
        self.backend.call("connect_fluidics")
        with self.assertRaisesRegex(RuntimeError, "corrections"):
            self.backend.call("set_channel_flow", {"channel_index": 0, "channel_flow_ul_min": 5})
        self.backend.call("apply_corrections")
        with patch.object(self.backend.engine.sdk, "set_sensor_regulation", side_effect=AssertionError("invalid write")), \
                patch.object(self.backend.engine.sdk, "set_pressure", side_effect=AssertionError("invalid write")):
            for index, target in ((-1, 1), (True, 1), (100, 1), (0, -1), (0, float("nan")), (0, 1e9)):
                with self.subTest(index=index, target=target), self.assertRaises(ValueError):
                    self.backend.call("set_channel_flow", {"channel_index": index, "channel_flow_ul_min": target})
            self.backend.engine.hardware.state.sensor_channels[0].smax = None
            with self.assertRaisesRegex(ValueError, "range unavailable"):
                self.backend.call("set_channel_flow", {"channel_index": 0, "channel_flow_ul_min": 5})
        self.backend.emergency_stop()
        # Nothing is latched: the operator can drive the rig again straight away.
        self.backend.call("set_channel_pressure", {"channel_index": 0, "channel_pressure_mbar": 10})
        self.backend.run(RunJob("stop", "acquisition", "stop_channel", {"channel_index": 0}))

    def test_desktop_imports_no_transport_or_terminal(self):
        result = subprocess.run([
            sys.executable, "-c",
            "import sys; from admet.ui.backend import DesktopBackend; "
            "b = DesktopBackend(simulated=True); "
            "assert not any(k.startswith('admet.mcp') for k in sys.modules); "
            "assert 'admet.core.control' not in sys.modules",
        ], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class AppIconTests(unittest.TestCase):
    def test_the_app_ships_its_logo_with_transparent_corners(self):
        from PySide6.QtGui import QImage
        from admet.ui import theme

        image = QImage(theme.asset("logo.png"))
        self.assertFalse(image.isNull())
        self.assertTrue(image.hasAlphaChannel())
        self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
        self.assertEqual(image.pixelColor(256, 256).alpha(), 255)
