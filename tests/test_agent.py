"""admet agent: scripts run on the rig over HTTP, the liquid budget kept, videos turned into frame grids."""

import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import numpy as np

from admet.agent import Agent, Budget, BudgetStore, parse_budget, serve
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
        self.assertEqual(job["thumbnails"], ["runs/20261201_120000_x/x_step01.grid.png"])
        self.assertFalse((folder / "x_step01.avi").exists())
        self.assertTrue((folder / "run.db").exists())
        grid = cv2.imread(str(folder / "x_step01.grid.png"), cv2.IMREAD_GRAYSCALE)
        self.assertEqual(grid.shape, (12 * 8, 32 * 8))
        self.assertGreater(int(np.mean(grid[-12:, -32:])), int(np.mean(grid[:12, 32:64])))     # later frames brighter
        self.assertEqual(agent.jobs[job["id"]].state, "done")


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
        self.assertIsNone(parse_budget(""))

    def test_the_budget_outlives_the_agent_until_a_refill(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = AdmetHome(tmp.name).ensure()
        source = object()

        first = Agent(home, TOKEN, parse_budget("oil=100,m1=10,m2=10"))
        first.budget.update(source, {0: 0.0, 1: 0.0, 2: 0.0})
        first.budget.update(source, {0: 30.0, 1: 4.0, 2: 0.0})
        first.stop()
        self.assertTrue((Path(home.control_dir) / "agent.db").exists())

        carried = Agent(home, TOKEN, parse_budget(""))
        self.assertEqual(carried.budget.as_dict()["oil"], {"limit_ul": 100.0, "used_ul": 30.0, "left_ul": 70.0})
        self.assertEqual(carried.budget.used["m1"], 4.0)
        carried.budget.update(source, {0: 0.0, 1: 0.0, 2: 0.0})
        carried.budget.update(source, {0: 0.0, 1: 7.0, 2: 0.0})          # m1 spent: written at once
        self.assertEqual(BudgetStore(Path(home.control_dir) / "agent.db").load()[1]["m1"], 11.0)

        spent = Agent(home, TOKEN)
        self.assertEqual(spent.budget.tripped, ["m1"])
        with self.assertRaisesRegex(RuntimeError, "spent on m1"):
            spent.submit("print(1)")

        refilled = Agent(home, TOKEN, parse_budget("oil=4000,m1=700,m2=700"))
        self.assertEqual(refilled.budget.tripped, [])
        self.assertEqual(refilled.budget.as_dict()["m1"]["used_ul"], 0.0)
        self.assertEqual(Agent(home, TOKEN).budget.limits, {"oil": 4000.0, "m1": 700.0, "m2": 700.0})


if __name__ == "__main__":
    unittest.main()
