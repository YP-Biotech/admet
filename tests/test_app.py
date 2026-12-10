"""The command line: serve runs the kernel, control and analyze are fronts on it, install-sdk fetches the SDK."""

import io
import json
import socket
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from unittest.mock import patch

from admet.app import build_parser, main

TOKEN = "test-token-123"


def _commands() -> dict:
    return build_parser()._subparsers._group_actions[0].choices  # type: ignore[attr-defined]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class SurfaceTests(unittest.TestCase):
    def test_the_command_line_is_serve_its_fronts_install_sdk_and_exec_with_the_registry_s_commands(self):
        from admet.kernel import commands

        self.assertEqual(set(_commands()), {"serve", "control", "analyze", "install-sdk", "exec"})
        shown = build_parser().format_help()
        for command in ("serve", "control", "analyze", "install-sdk", "exec"):
            self.assertIn(f"  {command} ", shown)
        one_shots = _commands()["exec"]._subparsers._group_actions[0].choices
        self.assertEqual(set(one_shots), {"fetch", "session", *commands.COMMANDS})
        shown = _commands()["exec"].format_help()
        self.assertIn("    stepped    steps of three pressures or flows, one recording, back to rest", shown)
        flat = " ".join(shown.split())                                          # argparse wraps the lines
        self.assertEqual(flat.count("(needs the rig)"), 5)                      # stepped, reference, wash, setup, view
        self.assertNotIn("(needs the rig)", flat.split(" run ", 1)[1])
        self.assertIn("    status     the liquid used, the session, the job under way, the analysis", shown)
        self.assertIn("    fetch      download a job's files", shown)
        for gone in ("agent", "describe", "rig", "export", "export-run", "run-reference", "get", "stepped", "status"):
            with self.subTest(gone=gone), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                build_parser().parse_args([gone])
            self.assertEqual(caught.exception.code, 2)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(["exec", "get", "runs/x"])
        args = build_parser().parse_args(["exec", "stepped", "--flows", "300,40,40", "--rig", "http://rig:8765",
                                          "--token", "t", "--name", "dose", "--out", "jobs"])
        self.assertEqual((args.command, args.exec_command, args.flows, args.rig, args.token, args.name, str(args.out),
                          args.simulated),
                         ("exec", "stepped", [(300.0, 40.0, 40.0)], "http://rig:8765", "t", "dose", "jobs", False))
        args = build_parser().parse_args(["exec", "setup", "--session", "etrack", "--budget", "5000,1000,1000"])
        self.assertEqual((args.session, args.budget, args.rig, str(args.out)), ("etrack", (5000.0, 1000.0, 1000.0), None, "rig_jobs"))
        args = build_parser().parse_args(["exec", "fetch", "20260612_081456_3e41d6", "--wait-analysis"])
        self.assertEqual((args.job, args.wait_analysis, str(args.out)), ("20260612_081456_3e41d6", True, "rig_jobs"))
        self.assertEqual(build_parser().parse_args(["exec", "continue", "abc", "31,21,36"]).text, "31,21,36")
        self.assertEqual(build_parser().parse_args(["exec", "session", "etrack"]).name, "etrack")

    def test_serve_parses_its_options_and_nothing_about_a_run(self):
        args = build_parser().parse_args(["serve"])
        self.assertEqual((args.gui, args.home, args.host, args.port, args.token, args.analyze_port),
                         (None, None, "0.0.0.0", 8765, None, 8080))
        self.assertEqual((args.simulated, args.temp), (False, False))
        args = build_parser().parse_args(["serve", "--gui", "analyze", "--home", "/h", "--host", "127.0.0.1",
                                          "--port", "8000", "--token", TOKEN, "--simulated", "--temp",
                                          "--analyze-port", "9000"])
        self.assertEqual((args.gui, args.home, args.host, args.port, args.token, args.analyze_port),
                         ("analyze", "/h", "127.0.0.1", 8000, TOKEN, 9000))
        self.assertEqual((args.simulated, args.temp), (True, True))
        for refused in (["--gui", "web"], ["--budget", "oil=1"], ["--keep-videos"], ["--data", "/srv/runs"]):
            with self.subTest(refused=refused), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                build_parser().parse_args(["serve", *refused])
            self.assertEqual(caught.exception.code, 2)

    def test_control_and_analyze_are_serve_with_a_gui_and_forward_their_options(self):
        for argv, expected in (
            (["control"], {"gui": "control", "home": None, "port": 8765}),
            (["control", "--home", "D:/admet"], {"gui": "control", "home": "D:/admet"}),
            (["analyze"], {"gui": "analyze", "host": "0.0.0.0", "analyze_port": 8080, "home": None, "port": 8765}),
            (["analyze", "--host", "127.0.0.1", "--port", "9000", "--home", "/h"],
             {"gui": "analyze", "host": "127.0.0.1", "analyze_port": 9000, "home": "/h", "port": 8765}),
        ):
            with self.subTest(argv=argv), patch("admet.app.run_serve", return_value=0) as served:
                self.assertEqual(main(argv), 0)
                args, = served.call_args.args
                self.assertEqual(args.command, "serve")
                self.assertEqual({key: getattr(args, key) for key in expected}, expected)

    def test_help_starts_nothing(self):
        for argv in (["serve", "--help"], ["control", "--help"], ["analyze", "--help"], ["exec", "--help"],
                     ["exec", "wash", "--help"]):
            with self.subTest(argv=argv), patch("admet.app.run_serve", side_effect=AssertionError("served")):
                with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
                    main(argv)
                self.assertEqual(caught.exception.code, 0)

    def test_serve_temp_makes_its_own_home_and_removes_it_however_the_kernel_ends(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(["serve", "--temp", "--home", "somewhere"])
        self.assertEqual(caught.exception.code, 2)
        seen = []

        def serve(args, home):
            seen.append((home.root, home.rig()))
            raise KeyboardInterrupt

        with patch("admet.app._serve", serve), redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(KeyboardInterrupt):
            main(["serve", "--temp", "--simulated"])
        root, rig = seen[0]
        self.assertTrue(root.name.startswith("admet-temp-"))
        self.assertFalse(root.exists())
        self.assertEqual((rig["camera"]["camera_height"], rig["optics"]["wall_px"]), (80, [15.0, 65.0]))
        self.assertIn("deleted", out.getvalue())


class ServeTests(unittest.TestCase):
    """admet serve started for real on a temporary home: the HTTP answers, the banner says plainly what it serves."""

    def serve(self, *argv, front=lambda args, agent, home: 0):
        port = _free_port()
        argv = ["serve", "--temp", "--token", TOKEN, "--host", "127.0.0.1", "--port", str(port), *argv]
        with patch("admet.app._front", front), redirect_stdout(io.StringIO()) as out:
            code = main(argv)
        return code, port, out.getvalue()

    def test_serve_simulated_temp_starts_answers_http_as_a_rig_and_stops(self):
        statuses, homes = [], []

        def front(args, agent, home):
            homes.append(home.root)
            request = urllib.request.Request(f"http://127.0.0.1:{args.port}/status",
                                             headers={"Authorization": f"Bearer {TOKEN}"})
            with urllib.request.urlopen(request, timeout=10) as response:
                statuses.append(json.loads(response.read()))
            return 0

        code, port, out = self.serve("--simulated", front=front)

        self.assertEqual(code, 0)
        self.assertEqual((statuses[0]["current"], statuses[0]["queued"]), (None, []))
        self.assertIn("  serves   rig, SIMULATED: a simulated camera and simulated Fluigent instruments", out)
        self.assertIn(f"  home     {homes[0]} (temporary: deleted when the kernel stops", out)
        self.assertIn(f"  http     http://127.0.0.1:{port}\n", out)
        self.assertIn("  gui      none (--gui control or --gui analyze attaches one)", out)
        self.assertIn(f"  log      {homes[0]}/agent/agent.log", out)
        self.assertIn("  budget   oil 4000 µL, m1 700 µL, m2 700 µL (from default; setup sets it)\n", out)
        self.assertIn("deleted", out)

    def test_without_instruments_or_simulation_serve_is_an_analysis_service_and_says_so(self):
        seen = []

        def front(args, agent, home):
            seen.append(agent.rig)
            return 0

        with patch("admet.app.instruments", return_value=[]):
            code, _port, out = self.serve(front=front)
        self.assertEqual(code, 0)
        self.assertIn("  serves   analysis only (no instruments): the rig's commands are refused", out)
        with patch("admet.app.instruments", return_value=["1 Basler camera(s)", "3 Fluigent instrument(s)"]):
            _code, _port, out = self.serve(front=front)
        self.assertIn("  serves   rig: 1 Basler camera(s), 3 Fluigent instrument(s)", out)
        self.assertEqual(seen, [False, True])

    def test_a_token_is_made_and_shown_when_none_is_given(self):
        port = _free_port()
        with patch.dict("os.environ", {"ADMET_AGENT_TOKEN": ""}), patch("admet.app._front", lambda *_: 0), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["serve", "--temp", "--simulated", "--host", "127.0.0.1", "--port", str(port)]), 0)
        self.assertIn(f"  http     http://127.0.0.1:{port} (token made for this start: ", out.getvalue())

    def test_a_port_in_use_is_reported_not_raised(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                code = main(["serve", "--temp", "--simulated", "--token", TOKEN, "--host", "127.0.0.1",
                             "--port", str(port)])
        self.assertEqual(code, 2)
        self.assertIn(f"Could not listen on 127.0.0.1:{port}", err.getvalue())


class GuiTests(unittest.TestCase):
    """--gui runs a front in the main thread on the kernel's own service, the HTTP serving beside it."""

    def serve(self, *argv):
        port = _free_port()
        with redirect_stdout(io.StringIO()) as out:
            code = main(["serve", "--temp", "--simulated", "--token", TOKEN, "--host", "127.0.0.1",
                         "--port", str(port), *argv])
        return code, port, out.getvalue()

    @unittest.skipUnless(find_spec("PySide6"), "needs the control extra")
    def test_gui_control_opens_the_control_window_on_the_kernels_service(self):
        seen = []

        def run_desktop(service, *, simulated=False, home=None):
            seen.append((service, simulated, home))
            return 0

        with patch("admet.ui.app.run_desktop", run_desktop):
            code, _port, out = self.serve("--gui", "control")

        self.assertEqual(code, 0)
        service, simulated, home = seen[0]
        self.assertTrue(service.home.root.name.startswith("admet-temp-"))
        self.assertEqual((simulated, home), (True, None))
        self.assertIn("  gui      control window, on this kernel's service; closing it stops the kernel", out)

    @unittest.skipUnless(find_spec("nicegui"), "needs the analyze extra")
    def test_gui_analyze_serves_the_analyze_page_on_its_own_port_and_prints_both(self):
        with patch("admet.app.run_analyze_server", return_value=0) as page:
            code, port, out = self.serve("--gui", "analyze", "--analyze-port", "18080")

        self.assertEqual(code, 0)
        self.assertEqual(page.call_args.args, ("127.0.0.1", 18080))
        self.assertEqual(list(page.call_args.kwargs), ["home"])
        self.assertTrue(page.call_args.kwargs["home"].split("/")[-1].startswith("admet-temp-"))
        self.assertIn(f"  http     http://127.0.0.1:{port}\n", out)
        self.assertIn("  gui      analyze page on http://127.0.0.1:18080", out)

    def test_a_gui_without_its_extra_is_refused_before_anything_starts(self):
        with patch("importlib.util.find_spec", return_value=None), patch("admet.app._serve") as served, \
                redirect_stderr(io.StringIO()) as err:
            code = main(["serve", "--gui", "control", "--temp", "--simulated"])
        self.assertEqual(code, 2)
        self.assertFalse(served.called)
        self.assertIn("uv sync --extra control", err.getvalue())


if __name__ == "__main__":
    unittest.main()
