"""The Experiment page: a table of runs designed in control, and Run next running them one after another."""

import json
import os
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from admet.ui import theme as ui  # noqa: E402
from admet.ui.backend import DesktopBackend  # noqa: E402
from admet.ui.control import ControlWindow  # noqa: E402
from admet.ui.experiment import HEADERS, ExperimentPanel  # noqa: E402

def pump(app, seconds=0.2):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(0.01)


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyleSheet(ui.stylesheet())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.api = DesktopBackend(simulated=True, home=tmp.name)
        self.addCleanup(self.api.shutdown)


class PanelTests(Case):
    def setUp(self):
        super().setUp()
        self.notes = []
        self.panel = ExperimentPanel(self.api, notify=lambda text, kind="primary": self.notes.append((text, kind)))

    def cell(self, row, header):
        return self.panel.table.item(row, HEADERS.index(header))

    def test_rows_are_added_duplicated_and_removed_and_kept_in_control_db(self):
        panel = self.panel
        experiment = panel.new_experiment("sweep")
        panel.add_run(oil=250)
        panel.table.selectRow(0)
        panel.duplicate_run()
        panel.add_run()
        self.assertEqual([run.run_id(experiment.code) for run in experiment.runs],
                         [f"{experiment.code}-0{n}" for n in (1, 2, 3)])
        self.assertEqual([run.oil for run in experiment.runs], [250, 250, 250])
        self.assertEqual(panel.table.rowCount(), 3)
        self.assertEqual(self.cell(0, "Condition").text(), "250/40/40")               # its setpoints, greyed
        panel.table.selectRow(2)
        self.assertTrue(panel.remove_run())

        stored = self.api.service.experiments.load(experiment.code)
        self.assertEqual((stored.name, len(stored.runs)), ("sweep", 2))

    def test_an_edited_cell_is_checked_and_a_value_that_cannot_run_is_put_back(self):
        panel = self.panel
        panel.new_experiment()
        run = panel.add_run()
        self.cell(0, "Oil").setText("350")
        self.cell(0, "Mode").setText("p")
        self.cell(0, "Stop s").setText("45")
        self.cell(0, "Video").setText("yes")
        self.assertEqual((run.oil, run.mode, run.stop_s, run.video), (350, "pressure", 45, True))
        self.assertEqual(self.cell(0, "Condition").text(), "350/40/40 mbar")
        self.cell(0, "Replicates").setText("many")
        self.assertEqual(run.replicates, 3)
        self.assertEqual(self.cell(0, "Replicates").text(), "3")
        self.assertEqual(self.notes[-1][1], "danger")
        self.cell(0, "Stop oil µL").setText("")
        self.cell(0, "Stop s").setText("")                                              # the last stop: refused
        self.assertEqual((run.stop_oil_ul, run.stop_s), (None, 45))

    def test_a_design_comes_in_as_json_and_goes_out_again(self):
        design = {"experiment": "imported", "code": "K7Q", "replicates": 2,
                  "runs": [{"oil": 300}, {"oil": 350, "condition": "high"}]}
        source = self.tmp / "design.json"
        source.write_text(json.dumps(design))
        first = self.panel.import_json(source)
        self.assertEqual(first.code, "K7Q")
        self.assertEqual([run.condition_text() for run in first.runs], ["300/40/40", "high"])
        again = self.panel.import_json(source)                 # the code is taken: a fresh one, new ids
        self.assertNotEqual(again.code, "K7Q")
        self.assertEqual(again.runs[0].run_id(again.code), f"{again.code}-01")

        target = self.tmp / "out.json"
        self.panel.export_json(target)
        written = json.loads(target.read_text())
        self.assertEqual([(run["id"], run["oil"], run["replicates"]) for run in written["runs"]],
                         [(f"{again.code}-01", 300, 2), (f"{again.code}-02", 350, 2)])

    def test_run_next_hands_over_the_first_row_not_done_and_mark_records_where_it_got_to(self):
        panel = self.panel
        experiment = panel.new_experiment()
        panel.add_run()
        panel.add_run(oil=250)
        asked = []
        panel.run_requested.connect(lambda exp, run: asked.append(run.run_id(exp.code)))
        panel.run_next()
        code = experiment.code
        panel.mark(f"{code}-01", "done", "run_folder_1")
        panel.run_next()
        panel.mark(f"{code}-02", "failed")
        panel.run_next()                                      # a failed row is taken up again
        panel.mark(f"{code}-02", "done", "run_folder_2")
        self.assertIsNone(panel.run_next())

        self.assertEqual(asked, [f"{code}-01", f"{code}-02", f"{code}-02"])
        self.assertEqual(self.cell(0, "Run folder").text(), "run_folder_1")
        self.assertEqual([run.state for run in experiment.runs], ["done", "done"])
        self.assertEqual(self.notes[-1][1], "success")


class RecoveryTests(Case):
    def stale_experiment(self):
        """An experiment whose first row a closed window left running, one replicate in."""
        from admet.core.experiments import Experiment

        experiment = Experiment("K7Q", "recover")
        experiment.add(replicates=3)
        experiment.add(oil=250)
        go = self.api.service.runs._new("k7q_01")
        go.write({"run_id": go.run_id, "state": "executing",
                  "events": [{"step_name": "K7Q-01 rep01", "outcome": "completed"},
                             {"step_name": "K7Q-01 rep02", "outcome": "running"}]})
        experiment.mark("K7Q-01", "running", go.run_id)
        self.api.service.experiments.save(experiment)
        return go.run_id

    def test_a_row_left_running_by_a_closed_window_is_interrupted_with_what_it_collected(self):
        folder = self.stale_experiment()
        asked, started = [], []
        panel = ExperimentPanel(self.api, confirm=lambda text, then: asked.append((text, then)))
        panel.run_requested.connect(lambda exp, run: started.append(run.run_id(exp.code)))
        first = panel.experiment.runs[0]
        self.assertEqual((first.state, first.collected, first.run_folders), ("interrupted", [1], [folder]))
        self.assertEqual(panel.table.item(0, HEADERS.index("State")).text(), "interrupted · 1/3")
        self.assertEqual(self.api.service.experiments.load("K7Q").runs[0].state, "interrupted")   # kept

        panel.run_next()                                             # the interrupted row, not the next one
        self.assertEqual(asked[0][0], "K7Q-01 was interrupted with 1 of 3 replicates collected. "
                                      "Continue with replicates 2, 3?")
        asked[0][1]()
        panel.table.selectRow(1)
        panel.run_selected()                                         # any row not done can be picked
        self.assertEqual(started, ["K7Q-01", "K7Q-02"])

    def test_a_row_this_window_is_running_is_left_alone(self):
        self.stale_experiment()
        panel = ExperimentPanel(self.api, is_live=lambda run_id: run_id == "K7Q-01")
        self.assertEqual(panel.experiment.runs[0].state, "running")
        notes = []
        panel.notify = lambda text, kind="primary": notes.append(text)
        panel.table.selectRow(0)
        self.assertIsNone(panel.run_selected())
        self.assertEqual(notes, ["K7Q-01 is running."])


class WindowTests(Case):
    def setUp(self):
        super().setUp()
        self.window = ControlWindow(self.api)
        self.addCleanup(self.window.close)
        self.window.show()
        pump(self.app)

    def wait(self, condition, seconds=15):
        """Until CONDITION, confirming each replicate's gate as the operator would."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pump(self.app, 0.05)
            if self.api.call("observe")["protocol"]["confirmation_message"]:
                self.gates += 1
                self.api.call("control_protocol", {"action": "confirm", "timeout_s": 0.1})
            if condition():
                return
        self.fail("timed out")

    def test_run_next_runs_a_row_marks_it_done_and_asks_before_the_next(self):
        window = self.window
        self.gates = 0
        self.api.call("connect_fluidics")
        self.api.call("apply_corrections")
        index = next(i for i, stage in enumerate(window.workflow.stages) if stage.id == "experiment")
        window._select_stage(index)
        pump(self.app)
        panel = window._experiment
        self.assertIsNotNone(panel)
        experiment = panel.new_experiment("two runs")
        panel.add_run(oil=30, cells=10, beads=10, stop_oil_ul=None, stop_s=0.2, replicates=2)
        panel.add_run(oil=40, replicates=1)
        code = experiment.code
        asked = []

        with patch.object(window, "_confirm", side_effect=lambda text, then, **_: asked.append((text, then))):
            panel.run_next()
            self.wait(lambda: experiment.runs[0].state == "done")
            self.wait(lambda: asked)

        stage = next(stage for stage in window.workflow.stages if stage.id == "experiment_run")
        editor = window.protocol_editors[stage.id]
        self.assertEqual(editor.plan["tag"], f"{code}-01")
        self.assertTrue(editor.library.isHidden() and editor.editor.isHidden())   # the row is the definition
        self.assertIsNone(editor.parameter_table)
        self.assertFalse(editor.table.isHidden())                                 # only the plan shows
        self.assertTrue(experiment.runs[0].run_folder)
        record = self.api.service.runs.open(experiment.runs[0].run_folder).read()
        self.assertEqual((record.get("run_code"), record.get("experiment")), (f"{code}-01", "two runs"))
        self.assertEqual(asked[0][0], f"Run {code}-01 is finished. Proceed to run {code}-02?")
        self.assertEqual(self.gates, 2)                       # one before each replicate

        asked[0][1]()                                          # Proceed
        self.wait(lambda: experiment.runs[1].state == "done")
        self.assertEqual([s.id for s in window.workflow.stages].count("experiment_run"), 1)
        stored = self.api.service.experiments.load(code)
        self.assertEqual([run.state for run in stored.runs], ["done", "done"])

    def test_a_custom_protocol_runs_with_the_next_id_of_the_days_custom_runs(self):
        window = self.window
        self.gates = 0
        self.api.call("connect_fluidics")
        self.api.call("apply_corrections")
        index = next(i for i, stage in enumerate(window.workflow.stages) if stage.id == "custom")
        window._select_stage(index)
        pump(self.app)
        editor = window._protocol_editor(window.workflow.stages[index])
        editor.set_document(CUSTOM)
        pump(self.app, 0.05)
        self.assertFalse(editor.library.isHidden() or editor.editor.isHidden())   # chosen and edited here
        editor.run_editors["condition"].setText("oil only")
        editor.build_plan()
        self.wait(lambda: editor.plan is not None)
        day = self.api.service.experiments.custom(date.today().isoformat())
        self.assertEqual((editor.plan["run_code"], editor.plan["condition"], editor.plan["experiment"]),
                         (f"{day.code}-01", "oil only", day.name))
        editor.execute()
        self.wait(lambda: editor.plan["state"] == "completed")
        self.wait(lambda: self.api.service.experiments.load(day.code).runs
                  and self.api.service.experiments.load(day.code).runs[0].state == "done")
        row = self.api.service.experiments.load(day.code).runs[0]
        self.assertEqual((row.protocol, row.condition, row.run_folder), ("custom_test", "oil only", editor.plan["run_id"]))

        previous = editor.plan["plan_id"]
        editor.build_plan()
        self.wait(lambda: editor.plan["plan_id"] != previous)
        self.assertEqual(editor.plan["run_code"], f"{day.code}-02")              # the next one
        self.assertNotIn(day.code, [window._experiment.chooser.itemData(i) for i in range(window._experiment.chooser.count())]
                         if window._experiment is not None else [])

        errors = []
        editor.set_document({**CUSTOM, "run": {"name": "oil 3"}})                 # names are not the protocol's
        with patch.object(editor, "error", side_effect=lambda exc: errors.append(str(exc))):
            editor.build_plan()
            self.wait(lambda: errors)
        self.assertIn("unknown", errors[0])

    def test_a_run_shows_its_measurements_only_when_it_declares_them(self):
        window = self.window
        self.gates = 0
        self.api.call("connect_fluidics")
        self.api.call("apply_corrections")
        index = next(i for i, stage in enumerate(window.workflow.stages) if stage.id == "custom")
        window._select_stage(index)
        pump(self.app)
        editor = window._protocol_editor(window.workflow.stages[index])
        errors = []
        with patch.object(editor, "error", side_effect=lambda exc: errors.append(str(exc))):
            for document in (CUSTOM, {**CUSTOM, "measurements": {"mass_mg": {"label": "Tube mass (mg)", "step": 1}}}):
                previous = (editor.plan or {}).get("plan_id")
                editor.set_document(document)
                editor.build_plan()
                self.wait(lambda: editor.plan is not None and editor.plan["plan_id"] != previous)
                editor.execute()
                self.wait(lambda: editor.plan["state"] == "completed")
                if "measurements" not in document:
                    self.assertTrue(editor.measurements.isHidden())          # nothing to type in: nothing shown
        self.assertEqual(errors, [])
        self.assertEqual(editor.measurements.run_id, editor.plan["run_id"])
        self.assertFalse(editor.measurements.isHidden())
        self.assertEqual(list(editor.measurements.cells), ["mass_mg"])

    def test_an_interrupted_row_goes_on_with_only_its_missing_replicate(self):
        from admet.core.experiments import Experiment

        window = self.window
        self.gates = 0
        self.api.call("connect_fluidics")
        self.api.call("apply_corrections")
        experiment = Experiment("M4T", "resume")
        experiment.add(oil=30, cells=10, beads=10, stop_oil_ul=None, stop_s=0.2, replicates=2)
        experiment.runs[0].state, experiment.runs[0].collected = "interrupted", [1]
        experiment.runs[0].run_folders = ["earlier_go"]
        self.api.service.experiments.save(experiment)
        index = next(i for i, stage in enumerate(window.workflow.stages) if stage.id == "experiment")
        window._select_stage(index)
        pump(self.app)
        panel = window._experiment
        with patch.object(window, "_confirm", side_effect=lambda text, then, **_: then()):
            panel.run_next()
            self.wait(lambda: panel.experiment.runs[0].state == "done")
        editor = window.protocol_editors["experiment_run"]
        self.assertEqual([step["name"] for step in editor.plan["steps"]], ["M4T-01 rep02"])   # only what was missing
        row = panel.experiment.runs[0]
        self.assertEqual((row.collected, len(row.run_folders), self.gates), ([1, 2], 2, 1))


CUSTOM = {"name": "custom_test", "steps": [{"sensor_setpoints": {"0": 10}, "trigger_type": "time",
                                            "trigger_params": {"duration_s": 0.2}, "on_complete": "zero"}]}


if __name__ == "__main__":
    unittest.main()
