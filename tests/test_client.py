"""The one-shot client: admet exec <command> on a kernel over HTTP or in this process, the session folders."""

import io
import json
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

from admet import agent as agent_module
from admet import rig_commands
from admet.agent import Agent, Console, serve
from admet.app import main
from admet.core.home import AdmetHome
from admet.kernel import client

TOKEN = "test-token-123"


class FolderTests(unittest.TestCase):
    def test_each_job_goes_in_its_session_s_folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name).resolve() / "rig_jobs"
        first = client.current_session(out, datetime(2026, 6, 12, 8, 0, 0))                # no session yet
        self.assertEqual(first, out / "session_20260612_080000")
        self.assertEqual(client.job_folder(out, "20260612_080100_aaaaaa", "view"), first / "view_20260612_080100_aaaaaa")
        session = client.new_session(out, "etrack", datetime(2026, 6, 12, 8, 13, 45))        # what setup does
        self.assertEqual(session, out / "etrack_20260612_081345")
        self.assertEqual(Path((out / ".current_session").read_text()), session)
        self.assertEqual(client.job_folder(out, "20260612_081456_3e41d6", "setup"), session / "setup_20260612_081456_3e41d6")
        self.assertEqual(client.job_folder(out, "20260612_082000_bbbbbb", "a run/1"), session / "a_run_1_20260612_082000_bbbbbb")
        self.assertEqual(client.new_session(out, "after lunch", datetime(2026, 6, 12, 13, 0)).name, "after_lunch_20260612_130000")

        (out / "20260601_100000_cccccc").mkdir()                                            # the old flat layout
        (first / "view_20260612_080100_aaaaaa").mkdir()
        self.assertEqual(client.find_job(out, "20260601_100000_cccccc"), out / "20260601_100000_cccccc")
        self.assertEqual(client.job_folder(out, "20260612_080100_aaaaaa", "other"), first / "view_20260612_080100_aaaaaa")
        self.assertIsNone(client.find_job(out, "20260612_090000_dddddd"))


class OneShotTests(unittest.TestCase):
    """admet <command> --rig URL against a simulated kernel served in this process."""

    def setUp(self):
        from dataclasses import replace

        from admet import guards

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = AdmetHome(self.root / "home").ensure()
        self.out = self.root / "rig_jobs"
        quick_rest = tuple(replace(c, hold_s=0.2) if c.field == "rest" else c for c in guards.CHECKS)
        self.enterContext(mock.patch.object(guards, "CHECKS", quick_rest))
        self.enterContext(mock.patch.object(agent_module, "_CONSOLE", Console(io.StringIO())))
        self.agent = Agent(self.home, TOKEN, simulated=True)
        server = serve(self.agent, "127.0.0.1", 0)
        self.addCleanup(lambda: (self.agent.stop(), server.shutdown()))
        self.url = f"http://127.0.0.1:{server.server_address[1]}"

    def shot(self, *argv, out=True):
        with redirect_stdout(io.StringIO()) as shown, redirect_stderr(io.StringIO()) as err:
            code = main(["exec", *argv, "--rig", self.url, "--token", TOKEN, *(["--out", str(self.out)] if out else [])])
        return code, shown.getvalue(), err.getvalue()

    def test_a_stepped_one_shot_runs_on_the_kernel_streams_its_output_and_fetches_its_files(self):
        code, text, _err = self.shot("stepped", "--pressures", "790,410,520", "--hold", "0.2", "--no-record", "--no-guards")
        self.assertEqual(code, 0, text)
        self.assertIn("stepped: 1 steps of 0.2 s by pressure (mbar)", text)
        self.assertIn("   1   790.0   410.0   520.0", text)
        self.assertRegex(text, r"done: result \{.*\"steps\": \[\{\"step\": 1, \"pressure\": \[790.0, 410.0, 520.0\]")
        sessions = [p for p in self.out.iterdir() if p.is_dir()]
        self.assertEqual(len(sessions), 1)
        self.assertTrue(sessions[0].name.startswith("session_"))
        folder, = sessions[0].iterdir()
        self.assertTrue(folder.name.startswith("stepped_"))
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["job.json", "script.py", "steps.json"])
        saved = json.loads((folder / "job.json").read_text())
        self.assertEqual((saved["name"], saved["state"]), ("stepped", "done"))
        self.assertTrue((folder / "script.py").read_text().startswith("RESULT = command('stepped', pressures=[(790.0, 410.0, 520.0)]"))
        self.assertEqual(Path((self.out / ".current_session").read_text()), sessions[0].resolve())

    def test_setup_starts_a_session_folder_named_by_session_and_the_jobs_after_it_go_there(self):
        with mock.patch.object(rig_commands, "session_setup", return_value={"id": 1}):
            code, text, _err = self.shot("setup", "--session", "etrack", "--no-camera")
        self.assertEqual(code, 0, text)
        self.assertIn("session folder", text)
        session, = (p for p in self.out.iterdir() if p.is_dir())
        self.assertTrue(session.name.startswith("etrack_"))
        self.assertTrue(any(p.name.startswith("setup_") for p in session.iterdir()))
        code, text, _err = self.shot("session", "after lunch")
        self.assertEqual(code, 0)
        after = Path((self.out / ".current_session").read_text())
        self.assertTrue(after.name.startswith("after_lunch_"))
        with mock.patch.object(rig_commands, "wash", return_value={"washed": 1}):
            code, text, _err = self.shot("wash", "--name", "rinse")
        self.assertEqual(code, 0, text)
        self.assertTrue(any(p.name.startswith("rinse_") for p in after.iterdir()))

    def test_run_sends_a_script_named_after_its_file_and_fetch_finds_its_folder_again(self):
        script = self.root / "newtest.py"
        script.write_text("print('hi there'); (out / 'note.txt').write_text('x'); RESULT = 7\n")
        code, text, _err = self.shot("run", str(script), "--keep-video")
        self.assertEqual(code, 0, text)
        self.assertIn("hi there", text)
        self.assertIn("done: result 7", text)
        folder = next(self.out.glob("session_*/newtest_*"))
        self.assertEqual((folder / "note.txt").read_text(), "x")
        job_id = folder.name.split("newtest_", 1)[1]
        self.assertTrue(self.agent.jobs[job_id].keep_video)
        (folder / "job.json").unlink()
        code, text, _err = self.shot("fetch", job_id)
        self.assertEqual(code, 0, text)
        self.assertIn(f"3 files in {folder}", text)
        self.assertEqual(json.loads((folder / "job.json").read_text())["result"], 7)
        self.assertEqual(len(list(self.out.glob("*/newtest_*"))), 1)
        code, text, err = self.shot("fetch", "20260101_000000_nojob")
        self.assertEqual((code, text), (1, ""))
        self.assertIn("404: no such job", err)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_a_recorded_one_shot_fetches_its_run_s_files_from_the_run_s_folder(self):
        from admet.agent import seed_simulated_rig
        from admet.engines.acquisition.camera import simulated
        from tests.test_agent import fake_analyser

        seed_simulated_rig(self.home)
        self.enterContext(mock.patch.object(simulated, "FPS", 400.0))
        self.enterContext(mock.patch.multiple(rig_commands, LEAD_S=0.2, TAIL_S=0.3))
        self.agent.analyse = fake_analyser()
        code, text, _err = self.shot("stepped", "--pressures", "790,410,520", "--hold", "0.3", "--no-guards")
        self.assertEqual(code, 0, text)
        folder = next(self.out.glob("session_*/stepped_*"))
        job_id = folder.name.split("stepped_", 1)[1]
        [word] = json.loads((folder / "job.json").read_text())["runs"]
        self.assertTrue({"job.json", "script.py", "steps.json", "grid.png", "data.csv", "report.png"}
                        <= {p.name for p in folder.iterdir()}, sorted(p.name for p in folder.iterdir()))
        self.assertEqual(sorted(p.name for p in (self.home.jobs_dir / job_id).iterdir()), ["job.json", "script.py"])
        self.assertEqual((folder / "steps.json").read_bytes(), (self.home.runs_dir / word / "steps.json").read_bytes())
        self.assertIn(f'"video": "{word}-1.avi"', text)
        code, text, _err = self.shot("fetch", job_id, "--wait-analysis")
        self.assertEqual(code, 0, text)
        self.assertIn(f"analysis of {word}: done, 300 droplets", text)
        self.assertTrue({"report2.png", "tracks.csv", "analysis.json"} <= {p.name for p in folder.iterdir()})
        self.assertEqual((folder / "analysis.json").read_bytes(), (self.home.runs_dir / word / "analysis.json").read_bytes())

    def test_service_commands_print_their_lines_and_continue_answers_a_waiting_job(self):
        code, text, _err = self.shot("status", out=False)
        self.assertEqual(code, 0)
        self.assertIn("liquid used: oil 0/4000 uL, m1 0/700 uL, m2 0/700 uL (budget from default)", text)
        self.assertIn("no job runs", text)
        code, text, _err = self.shot("jobs", out=False)
        self.assertEqual((code, text.strip()), (0, "no jobs yet"))
        code, text, _err = self.shot("sessions", "--limit", "3", out=False)
        self.assertEqual((code, text.strip()), (0, "no sessions kept yet"))
        code, text, err = self.shot("cancel", out=False)
        self.assertEqual((code, text), (1, ""))
        self.assertIn("409: no job runs", err)
        job = self.agent.submit("RESULT = wait_for_user('rest pressures?', answer=True)")
        end = time.monotonic() + 10
        while not job.waiting and time.monotonic() < end:
            time.sleep(0.02)
        code, text, _err = self.shot("continue", job.id, "31,21,36", out=False)
        self.assertEqual(code, 0)
        self.assertIn(f"job {job.name} ({job.id}) continued", text)
        end = time.monotonic() + 10
        while job.state == "running" and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(job.result, "31,21,36")
        code, text, _err = self.shot("jobs", out=False)
        self.assertIn(f"{job.id} {job.name:<20} done", text)
        code, text, _err = self.shot("estop", out=False)
        self.assertEqual(code, 0)
        self.assertIn("emergency stop:", text)

    def test_a_rig_command_is_refused_on_an_analysis_only_kernel(self):
        self.agent.rig = False
        code, text, err = self.shot("wash")
        self.assertEqual((code, text), (1, ""))
        self.assertIn("409: wash needs the rig: this kernel is analysis only", err)
        code, text, _err = self.shot("status", out=False)
        self.assertEqual(code, 0)

    def test_a_kernel_that_cannot_be_reached_is_said_not_raised(self):
        with redirect_stderr(io.StringIO()) as err:
            code = main(["exec", "status", "--rig", "http://127.0.0.1:9", "--token", TOKEN])
        self.assertEqual(code, 1)
        self.assertIn("no kernel at http://127.0.0.1:9", err.getvalue())


class LocalTests(unittest.TestCase):
    """Without --rig the command runs on a kernel started in this process for the call."""

    def test_a_service_command_prints_the_local_state_and_a_rig_command_needs_instruments_or_simulated(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        console = agent_module._CONSOLE
        handlers = list(agent_module.logging.getLogger("admet").handlers)
        self.addCleanup(lambda: agent_module.logging.getLogger("admet").handlers.__setitem__(slice(None), handlers))
        with mock.patch.dict("os.environ", {client.ENV_URL: ""}), mock.patch("admet.app.instruments", return_value=[]), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["exec", "status", "--home", str(home)]), 0)
            self.assertEqual(main(["exec", "wash", "--home", str(home), "--out", str(Path(tmp.name) / "rig_jobs")]), 1)
        self.assertIn("kernel in this process: analysis only", out.getvalue())
        self.assertIn("liquid used: oil 0/4000 uL", out.getvalue())
        self.assertIn("wash needs the rig: this kernel is analysis only", err.getvalue())
        self.assertIs(agent_module._CONSOLE, console)                                   # the console put back
        with mock.patch.dict("os.environ", {client.ENV_URL: ""}), redirect_stdout(io.StringIO()) as out:
            code = main(["exec", "stepped", "--pressures", "790,410,520", "--hold", "0.2", "--no-record", "--no-guards",
                         "--simulated", "--home", str(home), "--out", str(Path(tmp.name) / "rig_jobs")])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("kernel in this process: rig, SIMULATED", out.getvalue())
        self.assertIn("   1   790.0   410.0   520.0", out.getvalue())
        folder = next((Path(tmp.name) / "rig_jobs").glob("session_*/stepped_*"))
        self.assertTrue((folder / "steps.json").is_file())
        self.assertTrue((home / "jobs" / folder.name.split("stepped_", 1)[1] / "script.py").is_file())


if __name__ == "__main__":
    unittest.main()
