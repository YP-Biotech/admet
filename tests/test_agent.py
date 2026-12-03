"""admet agent: scripts run on the rig over HTTP, the liquid budget kept, videos turned into frame grids."""

import csv
import io
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import numpy as np

from admet import agent as agent_module
from admet.agent import Agent, Budget, Console, parse_budget, quick_edit_off, serve
from admet.core.home import AdmetHome

TOKEN = "test-token-123"


class AgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = AdmetHome(tmp.name).ensure()

    def start(self, budget=None):
        agent = Agent(self.home, TOKEN, budget)
        server = serve(agent, "127.0.0.1", 0)
        self.addCleanup(lambda: (agent.stop(), server.shutdown()))
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        return agent

    def call(self, method, path, body=None, token=TOKEN):
        request = urllib.request.Request(self.url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def wait(self, job_id, seconds=30):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            status, body = self.call("GET", f"/jobs/{job_id}")
            job = json.loads(body)
            if job["state"] in ("done", "failed", "cancelled"):
                return job
            time.sleep(0.1)
        self.fail("the job did not end")

    def submit(self, script):
        status, body = self.call("POST", "/jobs", {"script": script, "name": "t"})
        self.assertEqual(status, 201, body)
        return json.loads(body)["id"]

    def test_the_agent_console_shows_each_job_its_lines_and_how_it_ended(self):
        console = io.StringIO()
        with mock.patch.object(sys, "__stdout__", console):
            self.start()
            self.wait(self.submit('"""Lag check."""\nprint("step 1")'))
            self.wait(self.submit("raise ValueError('no flow')"))
            end = time.monotonic() + 5
            while "job t failed" not in console.getvalue() and time.monotonic() < end:
                time.sleep(0.05)
        text = console.getvalue()
        self.assertIn("job t (", text)
        self.assertIn("received: Lag check.", text)
        self.assertIn("  t | step 1", text)
        self.assertIn("job t done after", text)
        self.assertIn("job t failed after", text)
        self.assertIn("ValueError: no flow", text)
        self.assertIn("oil 0/", text)

    def test_a_script_runs_with_the_service_and_its_output_and_result_come_back(self):
        self.start()
        self.assertEqual(self.call("GET", "/status", token="wrong")[0], 401)
        job = self.wait(self.submit("print('hello'); (out / 'note.txt').write_text('x'); RESULT = {'n': 1}"))
        self.assertEqual((job["state"], job["result"]), ("done", {"n": 1}))
        self.assertIn("hello", job["output"])
        self.assertIn("note.txt", job["files"])
        self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/note.txt")[1], b"x")
        failed = self.wait(self.submit("raise ValueError('bad')"))
        self.assertEqual(failed["state"], "failed")
        self.assertIn("ValueError: bad", failed["error"])
        self.assertEqual(self.call("GET", "/data/../control/rig.json")[0], 403)          # nothing outside the data

    def test_a_spent_budget_stops_the_job_and_every_job_after_it(self):
        agent = self.start(parse_budget("m1=0.5"))
        script = """
import time
service.do("connect_fluidics", {"simulated": True}); service.do("apply_corrections")
doc = {"name": "f", "steps": [{"name": "f", "sensor_setpoints": {"1": 60}, "trigger_type": "time",
        "trigger_params": {"duration_s": 20}, "timeout_s": 40, "on_complete": "zero"}]}
service.execute_protocol_plan(service.plan_protocol("run_json_protocol", {"protocol": doc})["plan_id"])
while True:
    check()
    time.sleep(0.1)
"""
        job = self.wait(self.submit(script))
        self.assertEqual(job["state"], "cancelled", job["error"])
        self.assertIn("m1", job["error"])
        self.assertEqual(agent.budget.tripped, ["m1"])
        self.assertEqual(self.call("POST", "/jobs", {"script": "pass"})[0], 409)          # refused from now on
        end = time.monotonic() + 10                   # the stop lands on the protocol's own thread
        while agent.service.state()["running"] and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(agent.service.state()["running"])
        agent.service.do("disconnect_fluidics")

    def test_a_video_the_job_recorded_becomes_a_frame_grid_and_goes(self):
        import cv2

        agent = self.start()
        script = """
import cv2, numpy as np
folder = service.home.data_dir / "runs" / "20261201_120000_x"
folder.mkdir(parents=True)
writer = cv2.VideoWriter(str(folder / "x_step01.avi"), cv2.VideoWriter_fourcc(*"MJPG"), 30, (32, 12), False)
for i in range(100):
    writer.write(np.full((12, 32), i, np.uint8))
writer.release()
(folder / "run.db").write_bytes(b"kept")
"""
        job = self.wait(self.submit(script))
        folder = Path(self.home.data_dir) / "runs" / "20261201_120000_x"
        self.assertEqual(job["thumbnails"], ["grid.png"])
        self.assertIn("grid.png", job["files"])
        self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/grid.png")[1],
                         (folder / "grid.png").read_bytes())
        self.assertFalse((folder / "x_step01.avi").exists())
        self.assertTrue((folder / "run.db").exists())
        grid = cv2.imread(str(folder / "grid.png"), cv2.IMREAD_GRAYSCALE)
        self.assertEqual(grid.shape, (12 * 8, 32 * 8))
        self.assertGreater(int(np.mean(grid[-12:, -32:])), int(np.mean(grid[:12, 32:64])))     # later frames brighter
        self.assertEqual(agent.jobs[job["id"]].state, "done")

    def test_a_video_encoded_after_the_job_ended_still_becomes_its_grid_and_goes(self):
        agent = self.start()
        agent.encode_wait = 5.0
        script = """
import json, threading, time, cv2, numpy as np
folder = service.home.data_dir / "runs" / "20261201_120000_x"
folder.mkdir(parents=True)
info = folder / "x_step01.video.json"
info.write_text(json.dumps({"video": "x_step01.avi", "status": "recorded", "frames_captured": 50,
                            "width": 32, "height": 12}))

def encode():
    time.sleep(0.5)
    part = folder / "x_step01.part.avi"
    writer = cv2.VideoWriter(str(part), cv2.VideoWriter_fourcc(*"MJPG"), 30, (32, 12), False)
    for i in range(50):
        writer.write(np.full((12, 32), i, np.uint8))
    writer.release()
    part.replace(folder / "x_step01.avi")
    info.unlink()

threading.Thread(target=encode).start()
"""
        job = self.wait(self.submit(script))
        folder = Path(self.home.data_dir) / "runs" / "20261201_120000_x"
        self.assertEqual((job["thumbnails"], job["warnings"]), (["grid.png"], []))
        self.assertTrue((folder / "grid.png").is_file())
        self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/grid.png")[1], (folder / "grid.png").read_bytes())
        self.assertFalse((folder / "x_step01.avi").exists())

    def test_a_video_that_never_becomes_readable_is_kept_and_said(self):
        console = io.StringIO()
        with mock.patch.object(agent_module, "_CONSOLE", Console(console)):
            agent = self.start()
            agent.encode_wait = 0.3
            script = """
import json
folder = service.home.data_dir / "runs" / "20261201_120000_x"
folder.mkdir(parents=True)
(folder / "a_step01.avi").write_bytes(b"not a video")
(folder / "b_step02.avi").write_bytes(b"half a video")
(folder / "b_step02.video.json").write_text(json.dumps({"video": "b_step02.avi", "status": "encoding"}))
"""
            job = self.wait(self.submit(script))
            end = time.monotonic() + 5
            while "b_step02.avi" not in console.getvalue() and time.monotonic() < end:
                time.sleep(0.05)
        folder = Path(self.home.data_dir) / "runs" / "20261201_120000_x"
        self.assertEqual(job["thumbnails"], [])
        self.assertTrue((folder / "a_step01.avi").exists() and (folder / "b_step02.avi").exists())
        self.assertEqual(len(job["warnings"]), 2)
        self.assertIn("a_step01.avi", job["warnings"][1])
        self.assertIn("still encoding", job["warnings"][0])
        self.assertTrue(all(f"warning: {text}" in job["output"] for text in job["warnings"]))
        saved = json.loads((Path(self.home.root) / "agent" / "jobs" / job["id"] / "job.json").read_text())
        self.assertEqual(saved["warnings"], job["warnings"])
        self.assertIn("a_step01.avi", console.getvalue())
        self.assertIn("b_step02.avi", console.getvalue())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_each_recorded_run_leaves_its_grid_and_its_data_with_video_frames_in_the_job(self):
        self.start()
        script = """
from datetime import date
from admet.core import rundb
from tests.test_recording_tags import tagged_avi
day = date.today().isoformat()
for run_id in ("20261201_120000_a", "20261201_120100_b"):
    folder = service.home.data_dir / "runs" / run_id
    folder.mkdir(parents=True)
    tagged_avi(folder / "a_step01.avi", {"recording_id": "a", "first_frame_at": day + "T12:00:02.000",
               "acquisition_fps": 10.0, "frames_written": 100}, frames=100, width=32, height=12)
    rows = [{"timestamp": f"12:00:{i / 2:06.3f}", "elapsed_s": i / 2, "pressure_0_mbar": 100, "flow_0_ul_min": 5,
             "volume_0_ul": i} for i in range(30)]
    rows += [{"timestamp": f"12:00:{i:06.3f}", "elapsed_s": i, "recording_id": "a", "count": 3, "state": "ok"}
             for i in range(15)]
    rundb.write_timeline(folder / "run.db", rows, 1, 1)
"""
        job = self.wait(self.submit(script))
        self.assertEqual(job["state"], "done", job["error"])
        names = ["20261201_120000_a.grid.png", "20261201_120100_b.grid.png"]
        self.assertEqual(job["thumbnails"], names)
        self.assertTrue({*names, "20261201_120000_a.data.csv", "20261201_120100_b.data.csv",
                         "20261201_120000_a.report.png", "20261201_120100_b.report.png"} <= set(job["files"]))
        run = Path(self.home.data_dir) / "runs" / "20261201_120000_a"
        self.assertTrue(all((run / name).is_file() for name in ("grid.png", "data.csv", "report.png")))
        status, body = self.call("GET", f"/jobs/{job['id']}/files/20261201_120000_a.data.csv")
        self.assertEqual(status, 200)
        rows = list(csv.DictReader(io.StringIO(body.decode())))
        self.assertEqual({row["kind"] for row in rows}, {"fluidics", "qc"})
        self.assertEqual(rows[0]["t_s"], "0.000")
        self.assertIn("pressure_0_mbar", rows[0])
        framed = [row for row in rows if row["frame"]]
        self.assertTrue(framed and all(row["video"] == "a_step01.avi" for row in framed))
        self.assertTrue(all(0 <= int(row["frame"]) < 100 for row in framed))
        at = {(row["kind"], row["timestamp"]): row for row in rows}
        self.assertEqual(at["qc", "12:00:05.000"]["frame"], "30")
        self.assertEqual((at["fluidics", "12:00:01.000"]["frame"], at["qc", "12:00:13.000"]["frame"]), ("", ""))
        self.assertFalse(list((Path(self.home.data_dir) / "runs").rglob("*.avi")))

    def test_a_console_that_stops_taking_lines_never_stops_a_job_nor_the_status(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class Stuck(io.StringIO):
            def write(self, text):
                release.wait()
                return super().write(text)

        stuck = Stuck()
        with mock.patch.object(agent_module, "_CONSOLE", Console(stuck, size=5)):
            self.start()
            job = self.wait(self.submit("for i in range(50): print(i)"), seconds=10)
            self.assertEqual(self.call("GET", "/status")[0], 200)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["output"], [str(i) for i in range(50)])
        release.set()
        end = time.monotonic() + 5
        while "console lines dropped" not in stuck.getvalue() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn("console lines dropped", stuck.getvalue())

    def test_quick_edit_is_left_alone_off_windows_and_without_a_console(self):
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertFalse(quick_edit_off())
        with mock.patch.object(sys, "platform", "win32"):
            self.assertFalse(quick_edit_off())                     # no kernel32 here: nothing, and no error


class BudgetTests(unittest.TestCase):
    def test_only_what_the_sensors_deliver_counts_and_a_reconnect_starts_over(self):
        budget = Budget({"oil": 10.0, "m1": 5.0, "m2": 5.0})
        first, second = object(), object()
        budget.update(first, {0: 100.0, 1: 0.0, 2: 0.0})                 # the baseline
        budget.update(first, {0: 104.0, 1: 2.0, 2: 0.0})
        budget.update(first, {0: 103.0, 1: 2.0, 2: 0.0})                  # a falling reading is no delivery
        budget.update(second, {0: 0.0, 1: 0.0, 2: 0.0})                   # reconnected: counters from 0
        self.assertEqual(budget.update(second, {0: 7.0, 1: 2.0, 2: 0.0}), ["oil"])
        self.assertEqual((budget.used["oil"], budget.used["m1"]), (11.0, 4.0))
        with self.assertRaisesRegex(ValueError, "names oil"):
            parse_budget("water=3")


if __name__ == "__main__":
    unittest.main()
