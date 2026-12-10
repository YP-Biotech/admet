"""admet agent: scripts run on the rig over HTTP, one run per job, the liquid budget kept, videos turned into
frame grids and measured in full."""

import csv
import io
import json
import logging
import queue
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
from admet.agent import (Agent, Budget, Console, log_to_file, quick_edit_off, remove_temp_home, seed_simulated_rig,
                         serve, temp_home)
from admet.core.home import AdmetHome

TOKEN = "test-token-123"
TINY = {"oil": 0.5, "m1": 0.5, "m2": 0.5}


class AgentCase(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace

        from admet import guards

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = AdmetHome(tmp.name).ensure()
        quick_rest = tuple(replace(c, hold_s=0.2) if c.field == "rest" else c for c in guards.CHECKS)
        self.enterContext(mock.patch.object(guards, "CHECKS", quick_rest))     # the simulated pressures lag

    def start(self, budget=None, analyse=None, simulated=False):
        agent = Agent(self.home, TOKEN, budget, simulated=simulated)
        if analyse is not None:
            agent.analyse = analyse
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

    def analysed(self, job_id, seconds=20):
        """The job once each video it recorded is measured in full, or its analysis failed."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            job = json.loads(self.call("GET", f"/jobs/{job_id}")[1])
            if job["analysis"] and all(a["state"] in ("done", "failed") for a in job["analysis"].values()):
                return job
            time.sleep(0.05)
        self.fail("the analysis did not end")

    def waiting(self, job_id, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            job = json.loads(self.call("GET", f"/jobs/{job_id}")[1])
            if job["waiting"]:
                return job
            time.sleep(0.05)
        self.fail("the job never waited")

    def submit(self, script):
        status, body = self.call("POST", "/jobs", {"script": script, "name": "t"})
        self.assertEqual(status, 201, body)
        return json.loads(body)["id"]


class AgentTests(AgentCase):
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
        self.assertEqual(self.call("GET", "/runs/../admet.db")[0], 403)                  # nothing outside the runs
        self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/../script.py")[0], 404)
        self.assertEqual(json.loads(self.call("GET", "/runs")[1]), [])                   # no job recorded

    def test_a_spent_budget_stops_the_job_and_every_job_after_it(self):
        agent = self.start({"oil": 4000.0, "m1": 0.5, "m2": 700.0})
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
        script = OPEN_RUN + """
import cv2, numpy as np
writer = cv2.VideoWriter(str(folder / f"{folder.name}-1.avi"), cv2.VideoWriter_fourcc(*"MJPG"), 30, (32, 12), False)
for i in range(100):
    writer.write(np.full((12, 32), i, np.uint8))
writer.release()
"""
        job = self.wait(self.submit(script))
        self.assertEqual(job["state"], "done", job["error"])
        [word] = job["runs"]
        folder = Path(self.home.runs_dir) / word
        self.assertEqual(job["thumbnails"], ["grid.png"])
        self.assertIn("grid.png", job["files"])
        self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/grid.png")[1],
                         (folder / "grid.png").read_bytes())
        self.assertEqual(json.loads(self.call("GET", "/runs")[1]), [f"{word}/"])
        self.assertEqual(self.call("GET", f"/runs/{word}/grid.png")[1], (folder / "grid.png").read_bytes())
        job = self.analysed(job["id"])
        self.assertEqual(job["analysis"][word]["state"], "done")
        self.assertFalse((folder / f"{word}-1.avi").exists())
        self.assertTrue((folder / "run.db").exists())
        self.assertFalse((agent.jobs_dir / job["id"] / "grid.png").exists())                 # no copies in the job's
        grid = cv2.imread(str(folder / "grid.png"), cv2.IMREAD_GRAYSCALE)
        self.assertEqual(grid.shape, (12 * 8, 32 * 16))                                  # 100 frames of 128 places
        self.assertGreater(int(np.mean(grid[72:84, 96:128])), int(np.mean(grid[:12, 32:64])))   # frame 99 brighter
        self.assertEqual(agent.jobs[job["id"]].state, "done")
        record = agent.service.runs.open(word).read()
        self.assertEqual((record["kind"], record["job"], record["job_state"]), ("command", job["id"], "done"))

    def test_a_job_that_keeps_its_video_leaves_it_after_the_full_analysis(self):
        self.start(analyse=fake_analyser())
        status, body = self.call("POST", "/jobs", {"script": RECORD, "name": "kept", "keep_video": True})
        self.assertEqual(status, 201, body)
        job = self.analysed(json.loads(body)["id"])
        [word] = job["runs"]
        folder = Path(self.home.runs_dir) / word
        self.assertEqual(job["analysis"][word]["state"], "done")
        self.assertTrue((folder / f"{word}-1.avi").exists())
        self.assertTrue((folder / "analysis.json").exists())
        self.assertTrue(json.loads((Path(self.home.jobs_dir) / job["id"] / "job.json").read_text())["keep_video"])

    def test_a_video_encoded_after_the_job_ended_still_becomes_its_grid_and_goes(self):
        agent = self.start()
        agent.encode_wait = 5.0
        script = OPEN_RUN + """
import json, threading, time, cv2, numpy as np
video = f"{folder.name}-1"
info = folder / f"{video}.video.json"
info.write_text(json.dumps({"video": f"{video}.avi", "status": "recorded", "frames_captured": 50,
                            "width": 32, "height": 12}))

def encode():
    time.sleep(0.5)
    part = folder / f"{video}.part.avi"
    writer = cv2.VideoWriter(str(part), cv2.VideoWriter_fourcc(*"MJPG"), 30, (32, 12), False)
    for i in range(50):
        writer.write(np.full((12, 32), i, np.uint8))
    writer.release()
    part.replace(folder / f"{video}.avi")
    info.unlink()

threading.Thread(target=encode).start()
"""
        job = self.wait(self.submit(script))
        [word] = job["runs"]
        folder = Path(self.home.runs_dir) / word
        self.assertEqual((job["thumbnails"], job["warnings"]), (["grid.png"], []))
        self.assertTrue((folder / "grid.png").is_file())
        self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/grid.png")[1], (folder / "grid.png").read_bytes())
        self.analysed(job["id"])
        self.assertFalse((folder / f"{word}-1.avi").exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_a_run_of_two_segments_leaves_its_grids_and_its_data_with_the_video_frame_of_each_row(self):
        self.start()
        script = OPEN_RUN + """
from datetime import date
from admet.core import rundb
from tests.test_recording_tags import tagged_avi
day = date.today().isoformat()
word = folder.name
for n, second in ((1, 2), (2, 20)):
    tagged_avi(folder / f"{word}-{n}.avi", {"recording_id": f"{word}-{n}", "first_frame_at": f"{day}T12:00:{second:02d}.000",
               "acquisition_fps": 10.0, "frames_written": 100}, frames=100, width=32, height=12)
rows = [{"timestamp": f"12:00:{i / 2:06.3f}", "elapsed_s": 100 + i / 2, "pressure_0_mbar": 100, "flow_0_ul_min": 5,
         "volume_0_ul": i} for i in range(60)]
rows += [{"timestamp": f"12:00:{i:06.3f}", "elapsed_s": 100 + i, "recording_id": word, "count": 3, "state": "ok"}
         for i in range(30)]
rundb.write_timeline(folder / "run.db", rows, 1, 1)
"""
        job = self.wait(self.submit(script))
        self.assertEqual(job["state"], "done", job["error"])
        [word] = job["runs"]
        names = [f"{word}-1.grid.png", f"{word}-2.grid.png"]
        self.assertEqual(job["thumbnails"], names)
        self.assertTrue({*names, "data.csv", "report.png"} <= set(job["files"]))
        run = Path(self.home.runs_dir) / word
        self.assertTrue(all((run / name).is_file() for name in (*names, "data.csv", "report.png")))
        status, body = self.call("GET", f"/jobs/{job['id']}/files/data.csv")
        self.assertEqual(status, 200)
        rows = list(csv.DictReader(io.StringIO(body.decode())))
        self.assertEqual({row["kind"] for row in rows}, {"fluidics", "qc"})
        self.assertEqual(rows[0]["t_s"], "0.000")
        self.assertIn("pressure_0_mbar", rows[0])
        framed = [row for row in rows if row["frame"]]
        self.assertEqual({row["video"] for row in framed}, {f"{word}-1.avi", f"{word}-2.avi"})
        self.assertTrue(all(0 <= int(row["frame"]) < 100 for row in framed))
        job = self.analysed(job["id"])
        self.assertEqual({entry["state"] for entry in job["analysis"].values()}, {"done"})
        self.assertEqual(set(job["analysis"]), {f"{word}/{word}-1.avi", f"{word}/{word}-2.avi"})   # one per segment
        self.assertTrue({f"{word}-{n}.{name}" for n in (1, 2) for name in ("report2.png", "tracks.csv", "analysis.json")}
                        <= set(job["files"]))
        at = {(row["kind"], row["timestamp"]): row for row in rows}
        self.assertEqual((at["qc", "12:00:05.000"]["video"], at["qc", "12:00:05.000"]["frame"]), (f"{word}-1.avi", "30"))
        self.assertEqual((at["qc", "12:00:25.000"]["video"], at["qc", "12:00:25.000"]["frame"]), (f"{word}-2.avi", "50"))
        self.assertEqual((at["fluidics", "12:00:01.000"]["frame"], at["qc", "12:00:15.000"]["frame"]), ("", ""))
        self.assertFalse(list(Path(self.home.runs_dir).rglob("*.avi")))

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

    def test_a_job_waits_for_the_person_at_the_rig_until_continued_or_cancelled(self):
        agent = self.start()
        job_id = self.submit("RESULT = wait_for_user('swap the tubes')")
        self.assertEqual(self.waiting(job_id)["waiting"], "swap the tubes")
        self.assertEqual(json.loads(self.call("GET", "/status")[1])["waiting"], "swap the tubes")
        self.assertEqual(self.call("POST", f"/jobs/{job_id}/continue", {})[0], 200)
        job = self.wait(job_id)
        self.assertEqual((job["state"], job["result"], job["waiting"]), ("done", True, ""))
        self.assertEqual(self.call("POST", f"/jobs/{job_id}/continue", {})[0], 409)        # no longer waiting

        job_id = self.submit("wait_for_user('swap the tubes')")
        self.waiting(job_id)
        self.call("POST", f"/jobs/{job_id}/cancel", {})
        self.assertEqual(self.wait(job_id)["state"], "cancelled")

        lines = queue.Queue()
        threading.Thread(target=agent.read_console, args=(lines.get,), daemon=True).start()
        job_id = self.submit("RESULT = wait_for_user('swap the tubes')")
        self.waiting(job_id)
        lines.put("\n")                                                                     # Enter at the rig
        self.assertEqual(self.wait(job_id)["result"], True)
        job_id = self.submit("RESULT = wait_for_user('rest pressures?', answer=True)")
        self.waiting(job_id)
        lines.put(" 31,21,36\n")                                                           # typed at the rig
        self.assertEqual(self.wait(job_id)["result"], "31,21,36")
        job_id = self.submit("RESULT = wait_for_user('rest pressures?', answer=True)")
        self.waiting(job_id)
        self.call("POST", f"/jobs/{job_id}/continue", {"text": "30,20,35"})                 # typed on the Mac
        self.assertEqual(self.wait(job_id)["result"], "30,20,35")
        lines.put("")

    def test_the_status_shows_the_latest_finished_session_and_sessions_lists_them_all(self):
        from admet.rig_commands import SessionStore

        agent = self.start()
        store = SessionStore.of(agent.service)
        first = store.add(started_at="2026-12-04T10:00:00", state="done", reference_pressures=[500.0, 300.0, 350.0],
                          rest_final=[30.0, 20.0, 35.0])
        store.add(started_at="2026-12-04T11:00:00", state="cancelled")
        status = json.loads(self.call("GET", "/status")[1])
        self.assertEqual(status["session"], {"id": first, "started_at": "2026-12-04T10:00:00",
                                             "reference_pressures": [500.0, 300.0, 350.0],
                                             "rest_final": [30.0, 20.0, 35.0]})
        listed = json.loads(self.call("GET", "/sessions?limit=5")[1])
        self.assertEqual([found["state"] for found in listed], ["cancelled", "done"])
        status, body = self.call("POST", "/commands/sessions", {"args": {"limit": 1}})
        self.assertEqual((status, [found["state"] for found in json.loads(body)]), (200, ["cancelled"]))

    def test_the_budget_comes_from_the_latest_session_s_setup_else_the_default(self):
        from admet.rig_commands import SessionStore

        store = SessionStore(self.home.database)
        first = store.add(state="done", details={"budget": [5000.0, 1000.0, 900.0]})
        store.add(state="cancelled", details={"budget": [1.0, 1.0, 1.0]})
        agent = self.start()
        self.assertEqual((agent.budget.limits, agent.budget.source),
                         ({"oil": 5000.0, "m1": 1000.0, "m2": 900.0}, f"session {first}"))
        budget = json.loads(self.call("GET", "/status")[1])["budget"]
        self.assertEqual((budget["source"], budget["oil"]["limit_ul"], budget["m2"]["left_ul"]),
                         (f"session {first}", 5000.0, 900.0))
        self.assertEqual((Agent(self.home, TOKEN, TINY).budget.source, Agent(self.home, TOKEN, TINY).budget.limits), ("given", TINY))
        store.add(state="done", details={})
        plain = Agent(self.home, TOKEN)
        self.assertEqual((plain.budget.limits, plain.budget.source), (agent_module.DEFAULT_BUDGET, "default"))

    def test_commands_are_listed_and_a_command_with_its_arguments_is_a_job(self):
        agent = self.start(simulated=True)
        listed = json.loads(self.call("GET", "/commands")[1])
        stepped = next(found for found in listed if found["name"] == "stepped")
        self.assertEqual((stepped["needs"], stepped["job"], stepped["available"], stepped["one_of"]),
                         ("rig", True, True, ["pressures", "flows"]))
        self.assertIn({"name": "hold", "flag": "--hold", "type": "float", "help": "s each step is held", "required": False,
                       "positional": False, "optional": False, "default": 10.0}, stepped["parameters"])
        self.assertEqual([found["job"] for found in listed if found["name"] in ("status", "continue")], [False, False])
        status, body = self.call("POST", "/jobs", {"command": "stepped", "name": "dose",
                                                   "args": {"pressures": [[790, 410, 520]], "hold": 0.2, "record": False,
                                                            "guards": False, "keep_video": True}})
        self.assertEqual(status, 201, body)
        job = self.wait(json.loads(body)["id"])
        self.assertEqual((job["state"], job["name"], job["keep_video"]), ("done", "dose", True), job["error"])
        self.assertEqual([step["pressure"] for step in job["result"]["steps"]], [[790.0, 410.0, 520.0]])
        self.assertEqual((agent.jobs_dir / job["id"] / "script.py").read_text(),
                         "RESULT = command('stepped', pressures=[(790.0, 410.0, 520.0)], hold=0.2, record=False, "
                         "guards=False, keep_video=True)\n")
        for body, said in (({"command": "stepped", "args": {"hold": 1}}, "stepped takes one of --pressures, --flows"),
                           ({"command": "stepped", "args": {"flows": [[1, 2]]}},
                            "stepped: --flows: a step is three values, oil,m1,m2, not [1, 2]"),
                           ({"command": "wash", "args": {"ipa_s": "slow"}}, "wash: --ipa-s: not 'slow'"),
                           ({"command": "frobnicate"}, "no command 'frobnicate'"),
                           ({"command": "status"}, "status is not a job: it runs at once")):
            status, answer = self.call("POST", "/jobs", body)
            self.assertEqual((status, json.loads(answer)["error"]), (400, said))
        status, body = self.call("POST", "/commands/status", {})
        self.assertEqual((status, json.loads(body)["budget"]["source"]), (200, "default"))
        status, body = self.call("POST", "/commands/stepped", {"args": {}})
        self.assertEqual((status, json.loads(body)["error"]), (400, "stepped runs as a job: POST /jobs with command and args"))
        self.assertEqual(self.call("POST", "/commands/cancel", {})[0], 409)                  # no job runs
        self.assertEqual(self.call("POST", "/commands/jobs", {"args": {"limit": "x"}})[0], 400)

    def test_a_wash_counts_no_liquid_waits_for_empty_tubes_and_ends_at_zero(self):
        from admet import rig_commands

        agent = self.start(TINY)
        simulator = {"oil_l_calibration": "IPA", "cells_m_calibration": "H2O", "beads_m_calibration": "H2O"}
        with mock.patch.object(agent.service, "run", wraps=agent.service.run) as run, \
                mock.patch.object(rig_commands, "rig_corrections", return_value=simulator) as corrections:  # simulated M units have no IPA table
            job_id = self.submit("RESULT = rig.wash(ipa_s=1.5, dry_s=0.5, simulated=True)")
            job = self.waiting(job_id)
            self.assertIn("EMPTY tube", job["waiting"])
            self.assertTrue(agent.budget.on_hold)
            self.call("POST", f"/jobs/{job_id}/continue", {})
            job = self.wait(job_id)
        self.assertEqual(job["state"], "done", job["error"])
        self.assertEqual(corrections.call_args.kwargs, {"table": "IPA"})
        self.assertEqual(agent.budget.tripped, [])
        self.assertFalse(agent.budget.on_hold)
        self.assertEqual([phase["phase"] for phase in job["result"]["phases"]], ["ipa", "dry"])
        self.assertGreater(job["result"]["phases"][0]["flows"][0], 0)                        # IPA did flow
        actions = [(c.args[1], c.args[2]) for c in run.call_args_list if c.args[1].startswith("set_channel")]
        self.assertEqual(actions[:3], [("set_channel_flow", {"channel_index": i, "channel_flow_ul_min": f})
                                       for i, f in enumerate((300.0, 80.0, 80.0))])
        self.assertEqual(actions[-3:], [("set_channel_pressure", {"channel_index": i, "channel_pressure_mbar": 0.0})
                                        for i in range(3)])
        self.assertFalse(agent.service.state()["fluidics"])
        self.assertIn("wash: fluidics released: off", job["output"])

    def test_quick_edit_is_left_alone_off_windows_and_without_a_console(self):
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertFalse(quick_edit_off())
        with mock.patch.object(sys, "platform", "win32"):
            self.assertFalse(quick_edit_off())                     # no kernel32 here: nothing, and no error


class ConsoleCommandTests(AgentCase):
    def setUp(self):
        super().setUp()
        self.console = io.StringIO()
        self.enterContext(mock.patch.object(sys, "__stdout__", self.console))

    def type_in(self, agent):
        lines = queue.Queue()
        reader = threading.Thread(target=agent.read_console, args=(lines.get,), daemon=True)
        reader.start()
        self.addCleanup(lines.put, "")
        return lines, reader

    def said(self, text, seconds=10):
        end = time.monotonic() + seconds
        while text not in self.console.getvalue() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertIn(text, self.console.getvalue())

    def job_named(self, agent, name, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for job in list(agent.jobs.values()):
                if job.name == name:
                    return job
            time.sleep(0.02)
        self.fail(f"no job {name}")

    def test_a_typed_wash_or_stepped_is_an_ordinary_job(self):
        from admet import rig_commands

        agent = self.start()
        washes, stepped = [], rig_commands.stepped
        with mock.patch.object(rig_commands, "wash", lambda context, **given: washes.append(given) or {"washed": 1}), \
                mock.patch.object(rig_commands, "stepped",
                                  lambda context, steps, **given: stepped(context, steps, **given, simulated=True)):
            lines, _reader = self.type_in(agent)
            lines.put("wash --ipa-s 5 --dry 1000,1000,1000\n")
            job = self.wait(self.job_named(agent, "console-wash").id)
            lines.put('stepped --pressures "790,410,520" --hold 0.3 --no-record --label typed\n')
            stepped_job = self.wait(self.job_named(agent, "console-stepped").id)
        self.assertEqual((job["state"], job["result"]), ("done", {"washed": 1}))
        self.assertEqual(washes, [{"ipa_flows": (300.0, 80.0, 80.0), "ipa_s": 5.0,
                                   "dry_pressures": (1000.0, 1000.0, 1000.0), "dry_s": 120.0}])
        self.assertEqual(stepped_job["state"], "done", stepped_job["error"])
        self.assertEqual([step["pressure"] for step in stepped_job["result"]["steps"]], [[790.0, 410.0, 520.0]])
        self.assertEqual((agent.jobs_dir / job["id"] / "script.py").read_text(),
                         "RESULT = command('wash', ipa_s=5.0, dry=(1000.0, 1000.0, 1000.0))\n")
        self.assertEqual((agent.jobs_dir / stepped_job["id"] / "script.py").read_text(),
                         "RESULT = command('stepped', pressures=[(790.0, 410.0, 520.0)], hold=0.3, label='typed', record=False)\n")

    def test_help_lists_the_registry_and_a_rig_command_is_refused_on_an_analysis_only_kernel(self):
        from admet import rig_commands

        agent = self.start()
        agent.rig = False
        lines, _reader = self.type_in(agent)
        lines.put("help\n")
        self.said("  stepped ")
        self.said("(needs the rig: not on this kernel)")
        self.said("  continue JOB [TEXT]")
        with mock.patch.object(rig_commands, "wash", side_effect=AssertionError("washed")):
            lines.put("wash\n")
            self.said("wash: wash needs the rig: this kernel is analysis only (no instruments)")
        self.assertEqual(agent.jobs, {})
        job = self.wait(self.submit("RESULT = 1"))                                       # a script still runs
        self.assertEqual(job["result"], 1)
        status, body = self.call("POST", "/jobs", {"command": "wash", "args": {}})
        self.assertEqual(status, 409)
        self.assertIn("wash needs the rig", json.loads(body)["error"])
        listed = {found["name"]: found for found in json.loads(self.call("GET", "/commands")[1])}
        self.assertEqual((listed["wash"]["available"], listed["status"]["available"], listed["run"]["available"]),
                         (False, True, True))
        agent.rig = None                                                                  # not probed: allowed
        self.assertEqual(json.loads(self.call("GET", "/commands")[1])[0]["available"], True)

    def test_a_typed_stepped_with_keep_video_marks_the_job_and_status_says_the_budget_s_source(self):
        from admet import rig_commands

        agent = self.start()
        with mock.patch.object(rig_commands, "stepped", return_value={"kept": True}):
            lines, _reader = self.type_in(agent)
            lines.put("stepped --flows 300,40,40 --keep-video\n")
            job = self.wait(self.job_named(agent, "console-stepped").id)
        self.assertEqual(job["result"], {"kept": True})
        self.assertTrue(job["keep_video"])
        self.assertTrue(agent.jobs[job["id"]].keep_video)
        lines.put("status\n")
        self.said("liquid used: oil 0/4000 uL, m1 0/700 uL, m2 0/700 uL (budget from default)")
        self.said("no session set up yet")

    def test_while_a_job_waits_enter_answers_it_and_only_status_help_cancel_estop_run(self):
        agent = self.start()
        lines, _reader = self.type_in(agent)
        job_id = self.submit("RESULT = wait_for_user('swap the tubes')")
        self.waiting(job_id)
        lines.put("setup --no-camera\n")
        self.said("t waits for you: press Enter")
        lines.put("status\n")
        self.said(f"job t ({job_id}) running, waits: swap the tubes")
        self.said("liquid used: oil 0/4000 uL")
        self.assertEqual([job.name for job in agent.jobs.values()], ["t"])          # no setup queued
        lines.put(f"continue {job_id}\n")                                           # continue works meanwhile
        self.said(f"job t ({job_id}) continued")
        self.assertEqual(self.wait(job_id)["result"], True)

    def test_bad_input_says_so_and_the_reader_goes_on(self):
        agent = self.start()
        lines, reader = self.type_in(agent)
        for typed, said in (("frobnicate", "no command 'frobnicate'; type help"),
                            ("stepped --pressures 790,410", "stepped: argument --pressures: a step is three values"),
                            ("stepped --hold x", "stepped: argument --hold: not 'x'"), ('wash --ipa "300', "closing quotation"),
                            ("stepped --hold 2", "stepped: one of the arguments --pressures --flows is required"),
                            ("view --help", "--minutes MINUTES"), ("cancel", "cancel: no job runs"),
                            ("continue", "continue: the following arguments are required: JOB"),
                            ("continue nojob", "continue: no job nojob")):
            lines.put(typed + "\n")
            self.said(said)
        with mock.patch.object(agent, "status", side_effect=RuntimeError("status broke")):
            lines.put("status\n")
            self.said("status: status broke")
        lines.put("help\n")
        self.said("COMMAND --help")
        self.assertTrue(reader.is_alive())
        self.assertEqual(agent.jobs, {})



class AgentLogTests(AgentCase):
    def test_requests_go_to_the_log_file_and_only_warnings_reach_the_job_and_the_console(self):
        logger = logging.getLogger("admet")
        before = (logger.level, logger.propagate, list(logger.handlers))

        def restore():
            for handler in logger.handlers[len(before[2]):]:
                handler.close()
            logger.setLevel(before[0])
            logger.propagate, logger.handlers[:] = before[1], before[2]

        self.addCleanup(restore)
        console = io.StringIO()
        self.enterContext(mock.patch.object(sys, "__stdout__", console))
        path = log_to_file(self.home.root)
        self.start()
        script = ("import logging, time\nlogging.getLogger('admet.job').info('quiet')\n"
                  "logging.getLogger('admet.job').warning('careful')\ntime.sleep(0.5)\nprint('done')")
        job = self.wait(self.submit(script))
        self.assertEqual(job["state"], "done", job["error"])
        self.assertFalse([line for line in job["output"] if "GET " in line or "quiet" in line], job["output"])
        self.assertTrue(any(line.endswith("careful") and "WARNING" in line for line in job["output"]), job["output"])
        self.assertEqual(path, Path(self.home.root) / "logs" / "agent.log")
        text = path.read_text(encoding="utf-8")
        self.assertRegex(text, r"DEBUG .*\"GET /jobs/\S+ HTTP/1\.1\" 200")
        self.assertIn("INFO quiet", text)
        end = time.monotonic() + 5
        while "warning: careful" not in console.getvalue() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertIn("warning: careful", console.getvalue())
        self.assertNotIn("GET /", console.getvalue())


OPEN_RUN = """
service.do("connect_fluidics", {"simulated": True})
service.do("start_recording", {"recording_label": "x"})               # the job's first recording opens its run
service.do("stop_recording")
service.do("disconnect_fluidics")
folder = service.job_run().path
"""

RECORD = OPEN_RUN + """
import cv2, numpy as np
writer = cv2.VideoWriter(str(folder / f"{folder.name}-1.avi"), cv2.VideoWriter_fourcc(*"MJPG"), 30, (32, 12), False)
for i in range(20):
    writer.write(np.full((12, 32), i, np.uint8))
writer.release()
"""


def write_video(path, frames=20):
    import cv2

    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 30, (32, 12), False)
    for i in range(frames):
        writer.write(np.full((12, 32), i, np.uint8))
    writer.release()


def fake_analyser(frames=10, delay=0.0, log=None, fail=None, droplets=300):
    """An analysis of FRAMES frames, DELAY s each, each frame's start and end in LOG; FAIL raised;
    DROPLETS at 100 Hz."""
    def analyse(video, fps, optics, wait, progress, keep=None):
        for i in range(frames):
            wait()
            start = time.monotonic()
            time.sleep(delay)
            if log is not None:
                log.append((start, time.monotonic()))
            progress(100 * (i + 1) / frames)
        if fail:
            raise RuntimeError(fail)
        tracks = [{"droplet_id": i + 1, "first_frame": 10 * i, "last_frame": 10 * i + 5, "mean_diameter_um": 40.0 + i % 3,
                   "length_px": 20.0, "height_px": 18.0, "speed_mm_s": 3.0} for i in range(droplets)]
        return {"tracks": tracks, "frames": 10 * droplets, "fps": 1000.0, "microns_per_pixel": 2.0,
                "scale_source": "optics", "channel_width_um": 40.0}
    return analyse


class FullAnalysisTests(AgentCase):
    def test_a_recorded_video_is_measured_after_the_job_its_files_kept_and_the_video_removed(self):
        console = io.StringIO()
        with mock.patch.object(agent_module, "_CONSOLE", Console(console)):
            self.start(analyse=fake_analyser())
            job = self.analysed(self.wait(self.submit(RECORD))["id"])
        [word] = job["runs"]
        folder = Path(self.home.runs_dir) / word
        entry = job["analysis"][word]
        self.assertEqual((entry["state"], entry["progress"], entry["droplets"]), ("done", 100.0, 300))
        for name in ("report2.png", "tracks.csv", "analysis.json"):
            self.assertTrue((folder / name).is_file(), name)
            self.assertIn(name, job["files"])
            self.assertEqual(self.call("GET", f"/jobs/{job['id']}/files/{name}")[1], (folder / name).read_bytes())
        self.assertFalse((folder / f"{word}-1.avi").exists())
        summary = json.loads((folder / "analysis.json").read_text())
        self.assertEqual((summary["total_droplets"], summary["microns_per_pixel"], summary["scale_source"]),
                         (300, 2.0, "optics"))
        self.assertEqual(summary["steady"]["rate_hz"], 100.0)
        rows = list(csv.DictReader(io.StringIO((folder / "tracks.csv").read_text())))
        self.assertEqual((len(rows), rows[1]["t_s"]), (300, "0.0100"))
        saved = json.loads((Path(self.home.jobs_dir) / job["id"] / "job.json").read_text())
        self.assertEqual(saved["analysis"][word]["state"], "done")
        self.assertEqual(sorted(p.name for p in (Path(self.home.jobs_dir) / job["id"]).iterdir()), ["job.json", "script.py"])
        self.assertEqual(json.loads(self.call("GET", "/status")[1])["analysis"],
                         {"queued": 0, "pending": [], "current": None})
        end = time.monotonic() + 5
        while "done in" not in console.getvalue() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn(f"analysis of {word}/{word}-1.avi started", console.getvalue())
        self.assertIn("300 droplets", console.getvalue())

    def test_a_stepped_job_s_steps_are_summarised_in_steps_csv_and_analysis_json(self):
        self.start(analyse=fake_analyser(droplets=1000))
        script = RECORD + """
import json
(folder / "steps.json").write_text(json.dumps({"steps": [{"name": "step 1", "values": [800, 400, 500],
                                                          "start_s": 0.0, "end_s": 9.0}]}))
"""
        job = self.analysed(self.wait(self.submit(script))["id"])
        folder = Path(self.home.runs_dir) / job["runs"][0]
        self.assertIn("steps.csv", job["files"])
        rows = list(csv.DictReader(io.StringIO((folder / "steps.csv").read_text())))
        self.assertEqual([(r["step"], r["start_s"], r["end_s"], r["droplets"], r["steady"]) for r in rows],
                         [("step 1", "3.0000", "9.0000", "600", "1")])
        summary = json.loads((folder / "analysis.json").read_text())
        self.assertEqual((summary["channel_width_um"], summary["l_over_w"], summary["length_um"]), (40.0, 1.0, 40.0))
        self.assertEqual(summary["steps"][0]["l_over_w"], 1.0)
        header = (folder / "tracks.csv").read_text().splitlines()[0].split(",")
        self.assertTrue({"length_um", "width_um", "l_over_w", "volume_nl"} <= set(header))

    def test_a_video_left_unmeasured_is_measured_when_the_agent_starts(self):
        from admet.kernel.jobs import JobStore

        runs = Path(self.home.runs_dir)                                                  # runs of 0.2 keep their names
        write_video(runs / "20261201_120000_a" / "a_step01.avi")
        write_video(runs / "20261201_130000_b" / "b_step01.avi")                         # no job recorded it
        write_video(runs / "20261201_140000_c" / "c_step01.avi")
        (runs / "20261201_140000_c" / "analysis.json").write_text("{}")                  # measured already
        jobs = Path(self.home.jobs_dir) / "20261201_120000_abcdef"
        jobs.mkdir(parents=True)
        (jobs / "job.json").write_text(json.dumps({"id": jobs.name, "name": "old", "state": "done",
                                                   "runs": ["20261201_120000_a"], "thumbnails": ["grid.png"]}))
        JobStore(self.home.database).save({"id": jobs.name, "name": "old", "state": "done", "runs": ["20261201_120000_a"],
                                           "submitted_at": "2026-12-01T12:00:00"})
        self.start(analyse=fake_analyser())
        job = self.analysed(jobs.name)
        self.assertEqual(job["analysis"]["20261201_120000_a"]["state"], "done")
        self.assertTrue({"report2.png", "tracks.csv", "analysis.json"} <= set(job["files"]))
        self.assertFalse((runs / "20261201_120000_a" / "a_step01.avi").exists())
        end = time.monotonic() + 10
        while not (runs / "20261201_130000_b" / "analysis.json").exists() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue((runs / "20261201_130000_b" / "report2.png").is_file())
        end = time.monotonic() + 5                                                       # no job's: goes too
        while (runs / "20261201_130000_b" / "b_step01.avi").exists() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse((runs / "20261201_130000_b" / "b_step01.avi").exists())
        self.assertFalse((runs / "20261201_140000_c" / "report2.png").exists())

    def test_a_failed_analysis_keeps_the_video_and_says_so(self):
        self.start(analyse=fake_analyser(fail="no background"))
        job = self.analysed(self.wait(self.submit(RECORD))["id"])
        [word] = job["runs"]
        folder = Path(self.home.runs_dir) / word
        entry = job["analysis"][word]
        self.assertEqual((entry["state"], entry["error"]), ("failed", "no background"))
        self.assertTrue((folder / f"{word}-1.avi").exists())
        self.assertFalse((folder / "analysis.json").exists())
        self.assertTrue(any("full analysis" in w and "no background" in w for w in job["warnings"]))

    def test_the_walls_on_the_background_give_the_scale_when_the_optics_know_the_channel(self):
        import cv2

        from admet.core.full_analysis import analyse_video

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "walls.avi"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"MJPG"), 30, (64, 40), False)
            frame = np.full((40, 64), 200, np.uint8)
            frame[[4, 34], :] = 40
            for _ in range(30):
                writer.write(frame)
            writer.release()
            held = []
            walls = analyse_video(video, 100.0, {"microns_per_pixel": 1.5, "channel_width_um": 120.0},
                                  lambda: held.append(1), lambda *_: None)
            optics = analyse_video(video, 100.0, {"microns_per_pixel": 1.5}, lambda: None, lambda *_: None)
        self.assertEqual(walls["scale_source"], "walls")
        self.assertAlmostEqual(walls["microns_per_pixel"], 4.0, delta=0.2)
        self.assertEqual((optics["scale_source"], optics["microns_per_pixel"], optics["fps"]), ("optics", 1.5, 100.0))
        self.assertGreaterEqual(len(held), 30)                                           # asked before each frame


def write_train(path, frames=600, speed=23):
    """A small droplet train, 600 frames at 100 fps: four chunks of 150."""
    from tests.test_opencv_engine import write_train_video

    path.parent.mkdir(parents=True, exist_ok=True)
    write_train_video(path, frames=frames, speed=speed, spacing=114, width=320, height=60, radius=14)
    return path


class ChunkedAnalysisTests(unittest.TestCase):
    CHUNK = 150                    # frames: a 600-frame train is four chunks

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def analyse(self, video, wait=lambda: None, keep=None, chunk=CHUNK):
        """The analysis and how many pipeline runs it took."""
        from admet.core.full_analysis import analyse_video
        from admet.engines.opencv.pipeline import DropletPipeline

        runs, original = [], DropletPipeline.run

        def run(pipeline):
            runs.append(pipeline.config["video"]["start_frame"])
            return original(pipeline)

        with mock.patch.object(DropletPipeline, "run", run):
            result = analyse_video(video, 100.0, {"microns_per_pixel": 1.0, "channel_width_um": 72.0}, wait,
                                   lambda *_: None, keep=keep, chunk_frames=chunk)
        return result, len(runs)

    def test_a_video_measured_in_chunks_matches_one_pass(self):
        from admet.core.full_analysis import summarise

        video = write_train(self.tmp / "v.avi")
        whole, one = self.analyse(video, chunk=10**6)
        chunked, four = self.analyse(video)
        self.assertEqual((one, four, chunked["chunks"], chunked["frames"]), (1, 4, 4, 600))
        self.assertGreater(len(whole["tracks"]), 100)
        self.assertLessEqual(abs(len(chunked["tracks"]) - len(whole["tracks"])), len(whole["tracks"]) * 0.005)
        steps = [{"name": "a", "start_s": 0.0, "end_s": 3.0}, {"name": "b", "start_s": 3.0, "end_s": 6.0}]
        summaries = [summarise(r["tracks"], [], r["fps"], r["frames"], microns_per_pixel=r["microns_per_pixel"],
                               channel_width_um=72.0, steps=steps) for r in (whole, chunked)]
        self.assertEqual(summaries[0], summaries[1])
        self.assertEqual([t["droplet_id"] for t in chunked["tracks"]], list(range(1, len(chunked["tracks"]) + 1)))

    def test_a_stopped_analysis_resumes_after_its_kept_chunks_and_another_video_s_are_ignored(self):
        from admet.core.full_analysis import kept_share

        class Stop(BaseException):
            pass

        video, keep = write_train(self.tmp / "v.avi"), self.tmp / "keep"
        whole, _ = self.analyse(video)
        reads = []

        def stop_in_the_third_chunk():
            reads.append(1)
            if len(reads) > 2 * (self.CHUNK + 2 * 64) + 10:
                raise Stop()

        with self.assertRaises(Stop):
            self.analyse(video, stop_in_the_third_chunk, keep)
        self.assertEqual(kept_share(keep), 0.5)
        resumed, runs = self.analyse(video, keep=keep)
        self.assertEqual(runs, 2)                                                        # the last two only
        self.assertEqual(resumed, whole)
        other = write_train(self.tmp / "other.avi", frames=450, speed=19)
        fresh, runs = self.analyse(other, keep=keep)
        self.assertEqual((runs, kept_share(keep)), (3, 1.0))                             # all its own
        self.assertEqual(fresh, self.analyse(other)[0])


class AgentChunkTests(AgentCase):
    RUN = "20261201_120000_x"

    def agent(self, home):
        from functools import partial

        from admet.core.full_analysis import analyse_video

        agent = Agent(home, TOKEN)
        agent.analyse = partial(analyse_video, chunk_frames=ChunkedAnalysisTests.CHUNK)
        return agent

    def video(self, home):
        return write_train(Path(home.runs_dir) / self.RUN / "x_step01.avi")

    def outputs(self, home):
        folder = Path(home.runs_dir) / self.RUN
        summary = json.loads((folder / "analysis.json").read_text())
        summary.pop("analysis_s")
        return (folder / "tracks.csv").read_text(), summary

    def test_an_agent_stopped_mid_analysis_keeps_its_chunks_and_the_next_one_goes_on(self):
        from admet.engines.opencv.pipeline import DropletPipeline

        other = AdmetHome(Path(self.home.root) / "other").ensure()
        self.video(self.home)
        self.video(other)
        first, reads = self.agent(self.home), []
        analyse = first.analyse

        def stopping(video, fps, optics, wait, progress, keep=None):
            def counted():
                reads.append(1)
                if len(reads) == 2 * (ChunkedAnalysisTests.CHUNK + 2 * 64) + 10:
                    first._stop.set()
                wait()
            return analyse(video, fps, optics, counted, progress, keep=keep)

        first.analyse = stopping
        console = io.StringIO()
        with mock.patch.object(agent_module, "_CONSOLE", Console(console)):
            first._analyse(first._analyses.pop(0))
            folder = Path(self.home.runs_dir) / self.RUN
            self.assertFalse((folder / "analysis.json").exists())
            self.assertTrue((folder / "x_step01.avi").exists())
            self.assertTrue((folder / ".analysis" / "x_step01" / "progress.json").is_file())
            runs, original = [], DropletPipeline.run
            with mock.patch.object(DropletPipeline, "run", lambda p: runs.append(1) or original(p)):
                second = self.agent(self.home)
                second._analyse(second._analyses.pop(0))
            end = time.monotonic() + 5
            while "kept at 50 %" not in console.getvalue() and time.monotonic() < end:
                time.sleep(0.02)
        self.assertIn("analysis of 20261201_120000_x/x_step01.avi kept at 50 %, resumes on the next start",
                      console.getvalue())
        self.assertEqual(len(runs), 2)
        self.assertFalse((folder / ".analysis").exists())
        self.assertFalse((folder / "x_step01.avi").exists())
        third = self.agent(other)
        third._analyse(third._analyses.pop(0))
        self.assertEqual(self.outputs(self.home), self.outputs(other))

    def test_the_console_shows_every_10_percent_of_the_analysis_and_nothing_while_paused(self):
        self.video(self.home)
        agent, reads = self.agent(self.home), []
        analyse = agent.analyse

        def pausing(video, fps, optics, wait, progress, keep=None):
            def counted():
                reads.append(1)
                if len(reads) == ChunkedAnalysisTests.CHUNK + 2 * 64 + 10:
                    agent._job_active = True                                             # a job starts
                    threading.Timer(0.6, resume).start()
                wait()
            return analyse(video, fps, optics, counted, progress, keep=keep)

        def resume():
            with agent._gate:
                agent._job_active = False
                agent._gate.notify_all()

        agent.analyse = pausing
        console = io.StringIO()
        with mock.patch.object(agent_module, "_CONSOLE", Console(console)), \
                mock.patch.object(agent_module, "ANALYSIS_SAY_S", 0.0):
            agent._working, agent.analysing = True, agent._analyses.pop(0)
            agent._analyse(agent.analysing)
            end = time.monotonic() + 5
            while " done in " not in console.getvalue() and time.monotonic() < end:
                time.sleep(0.02)
        lines = [line.split("] ", 1)[1] for line in console.getvalue().splitlines()]
        name = f"analysis of {self.RUN}/x_step01.avi"
        steps = [line for line in lines if line.startswith(f"{name} ") and " % (chunk " in line]
        self.assertEqual([int(line.split()[3]) for line in steps], list(range(10, 100, 10)), lines)
        self.assertEqual([line.split("(chunk ")[1].split(",")[0] for line in steps],
                         ["1 of 4", "1 of 4", "2 of 4", "2 of 4", "2 of 4", "3 of 4", "3 of 4", "4 of 4", "4 of 4"])
        self.assertRegex(steps[0], r"elapsed, ~\d+:\d\d left\)$")
        paused = next(i for i, line in enumerate(lines) if "paused for job" in line)
        resumed = next(i for i, line in enumerate(lines) if "resumed at" in line)
        self.assertEqual(resumed, paused + 1)                                            # nothing said while paused

    def test_stopping_a_paused_analysis_keeps_its_chunks(self):
        self.video(self.home)
        agent, reads = self.agent(self.home), []
        analyse = agent.analyse

        def pausing(video, fps, optics, wait, progress, keep=None):
            def counted():
                reads.append(1)
                if len(reads) == ChunkedAnalysisTests.CHUNK + 2 * 64 + 10:
                    agent._job_active = True                                             # a job starts
                wait()
            return analyse(video, fps, optics, counted, progress, keep=keep)

        agent.analyse = pausing
        item = agent.analysing = agent._analyses.pop(0)
        thread = threading.Thread(target=agent._analyse, args=(item,))
        thread.start()
        end = time.monotonic() + 20
        while not item.entry.get("paused") and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(item.entry["paused"])
        agent.analysing = None                                                           # as the analyser leaves it
        agent.stop()
        thread.join(10)
        self.assertEqual((item.entry["state"], item.entry["progress"]), ("pending", 25.0))
        self.assertEqual(json.loads((item.kept / "progress.json").read_text())["done"], 1)


class GridTests(unittest.TestCase):
    def test_128_frames_cosine_spaced_are_denser_at_the_start_and_the_end(self):
        from admet.core.thumbnails import grid_positions

        positions = grid_positions(20000)
        gaps = np.diff(positions)
        self.assertEqual((len(positions), positions[0], positions[-1]), (128, 0, 19999))
        self.assertLess(max(gaps[0], gaps[-1]), gaps[len(gaps) // 2] / 5)
        self.assertEqual(grid_positions(50), list(range(50)))                           # every frame when fewer

    def test_a_frame_is_tinted_green_only_where_the_live_qc_near_it_measured_droplets_and_passed(self):
        import cv2

        from admet.core.thumbnails import frame_grid, grid_positions

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.avi"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"MJPG"), 30, (64, 32), False)
            for _ in range(400):
                writer.write(np.full((32, 64), 120, np.uint8))
            writer.release()
            qc = [{"kind": "qc", "frame": str(f), "cv_length_percent": "3", "cv_percent": "1", "rate_hz": "120", "n": "40"}
                  for f in range(0, 100, 10)]                                           # none from 100 to 290
            qc += [{"kind": "qc", "frame": "300", "cv_length_percent": "8", "rate_hz": "120", "n": "40"},
                   {"kind": "qc", "frame": "320", "cv_length_percent": "2", "rate_hz": "120", "n": "4"},
                   {"kind": "qc", "frame": "340", "cv_length_percent": "2", "rate_hz": "0", "n": "40"},
                   {"kind": "qc", "frame": "360", "cv_length_percent": "2", "rate_hz": "", "n": ""},
                   {"kind": "qc", "frame": "380", "cv_length_percent": "", "cv_percent": "3", "rate_hz": "120", "n": "3"}]
            out = frame_grid(video, Path(tmp) / "grid.png", frames=40, columns=8, qc_rows=qc, fps=100.0)
            plain = frame_grid(video, Path(tmp) / "plain.png", frames=40, columns=8)
            grid, untinted = cv2.imread(str(out)).astype(int), cv2.imread(str(plain)).astype(int)
        self.assertEqual(grid.shape, (32 * 5, 64 * 8, 3))
        for k, index in enumerate(grid_positions(400, 40)):
            row, column = divmod(k, 8)
            tile = grid[row * 32 + 16:(row + 1) * 32, column * 64:(column + 1) * 64]
            green = float(np.mean(tile[:, :, 1] - tile[:, :, 2]))
            self.assertEqual(green > 20, index <= 190, index)          # a real measurement, CV of L 3 %, within 1 s
        self.assertLess(float(np.abs(untinted[:, :, 1] - untinted[:, :, 2]).mean()), 5)


class SimulatedAgentTests(AgentCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_a_simulated_agent_records_a_stepped_run_on_its_own_camera_and_fluidics(self):
        from admet import rig_commands
        from admet.engines.acquisition.camera import simulated
        from admet.engines.acquisition.camera.tags import read_recording_tag

        seed_simulated_rig(self.home)
        self.enterContext(mock.patch.object(simulated, "FPS", 400.0))       # fewer frames, the same path
        self.enterContext(mock.patch.multiple(rig_commands, LEAD_S=0.2, TAIL_S=0.3))
        agent = self.start(simulated=True, analyse=fake_analyser())
        agent.keep_videos = True
        with mock.patch.object(agent.service, "do", wraps=agent.service.do) as do:
            job = self.wait(self.submit("RESULT = rig.stepped(steps=[(790, 410, 520)], hold_s=0.5)"), seconds=60)
        self.assertEqual(job["state"], "done", job["error"])
        self.assertIn(mock.call("connect_fluidics", {"simulated": True}), do.call_args_list)
        recording = job["result"]["recording"]
        self.assertGreater(recording["frames_recorded"], 100)
        self.assertAlmostEqual(recording["acquisition_fps"], 400.0, delta=40)
        self.assertEqual(job["thumbnails"], ["grid.png"])
        [word] = job["runs"]
        run = Path(self.home.runs_dir) / word
        [video] = run.glob("*.avi")
        self.assertEqual(video.name, f"{word}-1.avi")
        tag = read_recording_tag(video)
        self.assertEqual(tag["frames_written"], recording["frames_recorded"])
        self.assertAlmostEqual(tag["acquisition_fps"], recording["acquisition_fps"], delta=20)
        record = agent.service.runs.open(word).read()
        self.assertEqual((record["kind"], record["job"], record["name"], record["session"]), ("command", job["id"], "stepped", None))
        self.assertEqual((record["camera"]["camera_height"], record["optics"]["microns_per_pixel"]), (80, 2.5))
        self.assertEqual([r["recording_id"] for r in record["recordings"]], [f"{word}-1"])
        self.assertEqual(record["recording"]["video_path"], f"{word}-1.avi")
        [listed] = agent.service.runs.list()
        self.assertEqual((listed["run_id"], listed["name"], listed["recordings"], listed["state"]),
                         (word, "stepped", [f"{word}-1"], "completed"))
        self.assertEqual(json.loads((run / "steps.json").read_text())["steps"][0]["name"], "step 1")
        self.assertFalse((agent.jobs_dir / job["id"] / "steps.json").exists())
        shown = json.loads(self.call("POST", "/commands/jobs", {})[1])
        self.assertEqual((shown[-1]["id"], shown[-1]["runs"]), (job["id"], [word]))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_a_camera_moved_mid_step_pauses_at_rest_and_restarts_the_step_in_a_new_segment(self):
        from admet import guards, rig_commands
        from admet.engines.acquisition.camera import simulated

        from admet.core import full_analysis

        seed_simulated_rig(self.home)
        self.enterContext(mock.patch.object(simulated, "FPS", 400.0))
        self.enterContext(mock.patch.multiple(rig_commands, LEAD_S=0.2, TAIL_S=0.3, WARMUP_S=0.3))
        self.enterContext(mock.patch.object(guards, "REFERENCE_S", 0.5))
        self.enterContext(mock.patch.object(full_analysis, "STEP_SKIP_S", 0.5))     # 2 s steps still give a row
        agent = self.start(simulated=True, analyse=fake_analyser())
        events, set_pressures = [], rig_commands.set_pressures

        def apply(service, values):
            values = tuple(float(v) for v in values)
            events.append(values)
            set_pressures(service, values)
            if values == (790.0, 410.0, 520.0) and events.count(values) == 1:     # the chip moves under the camera
                agent.service.engine("acquisition").camera.device._frames = simulated.frames_at(320, 80, 0, 10)

        def window(context, sensor_s, roi_s, width_um, *, again=False, must_accept=False, ask=True):
            events.append(("window", again, must_accept, ask))
            self.enterContext(mock.patch.object(simulated, "WALLS", (5.0, 55.0)))   # the chip stays where it moved to
            return ({"offset_x": 0, "offset_y": 0}, {"channel_width_um": 125.0, "frame": [320, 80],
                                                     "microns_per_pixel": 2.5, "wall_px": [15.0, 65.0]})

        self.enterContext(mock.patch.object(rig_commands, "set_pressures", apply))
        self.enterContext(mock.patch.object(rig_commands, "_place_camera", window))
        job = self.wait(self.submit("RESULT = rig.stepped(steps=[(700, 300, 400), (790, 410, 520)], hold_s=2.0, "
                                    "guards={'walls': {'hold_s': 0.4}, 'scale': {'hold_s': 0.4}, 'frames': {'hold_s': 1.0}})"),
                        seconds=60)
        self.assertEqual(job["state"], "done", job["error"])
        rest = tuple(rig_commands.REST)
        self.assertEqual(events, [(700.0, 300.0, 400.0), (790.0, 410.0, 520.0), rest, ("window", True, True, True),
                                  (790.0, 410.0, 520.0), (790.0, 410.0, 520.0), rest])     # warm-up, then the step
        pause, = job["result"]["pauses"]
        self.assertTrue(pause["why"].startswith("camera moved: "), pause)
        self.assertEqual((pause["step"], pause["segment_before"], pause["segment_after"]), (2, 1, 2))
        self.assertEqual(([round(w) for w in pause["walls_before"]], pause["walls_after"]), ([15, 65], [15.0, 65.0]))
        self.assertEqual([round(w) for w in pause["walls_seen"]], [5, 55])
        self.assertEqual([step["step"] for step in job["result"]["steps"]], [1, 2])
        self.assertEqual(len(job["result"]["recording"]["segments"]), 2)
        guard_events = job["result"]["guard_events"]
        trips = [e for e in guard_events if e["kind"] == "trip" and e["check"] in ("walls", "scale", "frames")]
        self.assertEqual([(t["check"], t["action"], t["step"]) for t in trips],
                         [("walls", ["pause_and_ask", "repeat_step"], 2)])
        references = [e for e in guard_events if e["kind"] == "reference"]        # the start, then after the window
        self.assertEqual([[round(w) for w in r["walls"]] for r in references], [[15, 65], [5, 55]])
        self.assertEqual([r["session"] for r in references], [None, None])     # the rig has optics, no session
        [word] = job["runs"]                                                   # one run, two segments inside it
        run = Path(self.home.runs_dir) / word
        document = json.loads((run / "steps.json").read_text())
        self.assertEqual([(s["name"], s["segment"], s["video"]) for s in document["steps"]],
                         [("step 1", 1, f"{word}-1.avi"), ("step 2 (interrupted)", 1, f"{word}-1.avi"),
                          ("step 2", 2, f"{word}-2.avi")])
        self.assertEqual([(s["segment"], s["recording_id"], s["video"]) for s in document["segments"]],
                         [(1, f"{word}-1", f"{word}-1.avi"), (2, f"{word}-2", f"{word}-2.avi")])   # beside steps.json
        self.assertEqual([s["video"] for s in job["result"]["recording"]["segments"]], [f"{word}-1.avi", f"{word}-2.avi"])
        self.assertEqual(document["pauses"][0]["step"], 2)
        self.assertEqual([e["check"] for e in document["guard_events"]], [e["check"] for e in guard_events])
        self.assertEqual(job["thumbnails"], [f"{word}-1.grid.png", f"{word}-2.grid.png"])
        record = agent.service.runs.open(word).read()
        self.assertEqual([r["recording_id"] for r in record["recordings"]], [f"{word}-1", f"{word}-2"])
        self.assertEqual([r["video_path"] for r in record["recordings"]], [f"{word}-1.avi", f"{word}-2.avi"])
        self.assertEqual(agent.service.runs.list()[0]["recordings"], [f"{word}-1", f"{word}-2"])
        analysed = self.analysed(job["id"])
        self.assertEqual({key: a["state"] for key, a in analysed["analysis"].items()},
                         {f"{word}/{word}-1.avi": "done", f"{word}/{word}-2.avi": "done"})   # one analysis per segment
        steps = {n: [row["step"] for row in csv.DictReader(io.StringIO((run / f"{word}-{n}.steps.csv").read_text()))]
                 for n in (1, 2)}
        self.assertEqual(steps, {1: ["step 1", "step 2 (interrupted)"], 2: ["step 2"]})   # each segment its own steps
        self.assertTrue({f"{word}-{n}.{name}" for n in (1, 2) for name in ("report2.png", "tracks.csv", "steps.csv", "analysis.json")}
                        <= set(analysed["files"]))

    def test_a_temporary_home_is_made_fresh_and_removed_with_its_log(self):
        root = temp_home()
        self.assertTrue(root.is_dir() and root.name.startswith("admet-temp-"))
        self.assertEqual(list(root.iterdir()), [])
        home = AdmetHome(root).ensure()
        seed_simulated_rig(home)
        self.assertEqual(home.rig()["optics"]["microns_per_pixel"], 2.5)
        handlers = list(logging.getLogger("admet").handlers)
        self.addCleanup(lambda: logging.getLogger("admet").handlers.__setitem__(slice(None), handlers))
        log_to_file(root)
        remove_temp_home(root)
        self.assertFalse(root.exists())
        self.assertFalse(any(isinstance(h, logging.FileHandler) for h in logging.getLogger("admet").handlers))


class JobsIndexTests(AgentCase):
    def test_the_jobs_survive_a_restart_through_the_index_and_one_cut_short_is_cancelled(self):
        from admet.kernel import commands
        from admet.kernel.jobs import JobStore

        agent = self.start()
        done = self.wait(self.submit("RESULT = 7"))
        failed = self.wait(self.submit("raise ValueError('bad')"))
        rows = JobStore(self.home.database).list()
        self.assertEqual([(row["id"], row["name"], row["state"], row["runs"]) for row in rows],
                         [(done["id"], "t", "done", []), (failed["id"], "t", "failed", [])])
        self.assertTrue(all(row["submitted_at"] and row["started_at"] and row["ended_at"] for row in rows))
        JobStore(self.home.database).save({**rows[0], "id": "20261210_090000_abcdef", "state": "running",
                                           "submitted_at": "2999-01-01T00:00:00", "runs": ["otter"]})   # a kernel died on it
        agent.stop()

        again = Agent(self.home, TOKEN)

        self.assertEqual([(job.id, job.state) for job in again.jobs.values()],
                         [(done["id"], "done"), (failed["id"], "failed"), ("20261210_090000_abcdef", "cancelled")])
        self.assertEqual((again.jobs[done["id"]].result, again.jobs[done["id"]].output), (7, []))   # job.json's
        self.assertIn("kernel stopped while the job was running", again.jobs["20261210_090000_abcdef"].error)
        self.assertEqual(again.jobs["20261210_090000_abcdef"].runs, ["otter"])
        listed = commands.get("jobs")(again, limit=2)
        self.assertEqual([(j["id"], j["state"], j["runs"]) for j in listed],
                         [(failed["id"], "failed", []), ("20261210_090000_abcdef", "cancelled", ["otter"])])
        self.assertEqual(JobStore(self.home.database).list()[-1]["state"], "cancelled")      # written back
        self.assertEqual(json.loads((self.home.jobs_dir / "20261210_090000_abcdef" / "job.json").read_text())["state"],
                         "cancelled")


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
        self.assertEqual(budget.as_dict()["source"], "default")
        budget.reset({"oil": 20.0, "m1": 5.0, "m2": 5.0}, "session 3")           # setup: counters over, baseline kept
        self.assertEqual((budget.used, budget.tripped, budget.source), ({"oil": 0.0, "m1": 0.0, "m2": 0.0}, [], "session 3"))
        self.assertEqual(budget.update(second, {0: 9.0, 1: 2.0, 2: 0.0}), [])
        self.assertEqual(budget.used["oil"], 2.0)


if __name__ == "__main__":
    unittest.main()
