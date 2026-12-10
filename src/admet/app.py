"""The admet command: serve the kernel, with the control window or the analyze page on it; install the SDK."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from typing import Any

SERVE_PORT = 8765
ANALYZE_PORT = 8080
GUI_EXTRAS = {"control": ("PySide6", "control"), "analyze": ("nicegui", "analyze")}   # --gui: its module, its extra
HOME_HELP = "the folder the kernel works in: data/runs, control/agent.db, agent/jobs (default: ADMET_HOME or ~/.admet)"
HOST_HELP = "the network interface HTTP listens on: 127.0.0.1 for this machine only, 0.0.0.0 for the network (default)"
DATA_HELP = "another folder of runs the analyze page watches beside the home's data folder, for example the export " \
            "folder on the server"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="admet", description="ADMET: the kernel that drives the rig and analyses its runs")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    serve = sub.add_parser(
        "serve", help="run the kernel: its console, HTTP for other computers, the jobs and the analysis",
        description="Runs the kernel. With a camera and fluidics, or --simulated, the rig's commands are available; "
                    "without, it is an analysis service. A job sent over HTTP is a Python script run with the rig's "
                    "ADMET service; every request needs the token. Nothing about a run is an option here: the liquid "
                    "budget and whether videos are kept are set on the running kernel (its console's set command). "
                    "--gui opens the control window or the analyze page beside it, in this process.")
    serve.add_argument("--gui", choices=("control", "analyze"),
                       help="a window on the kernel: the control window (Qt), or the analyze page on --gui-port")
    serve.add_argument("--home", help=HOME_HELP)
    serve.add_argument("--host", default="0.0.0.0", help=HOST_HELP)
    serve.add_argument("--port", type=int, default=SERVE_PORT, help="the kernel's HTTP port (default: 8765)")
    serve.add_argument("--token", help="the token every HTTP request must carry (default: $ADMET_AGENT_TOKEN, "
                                       "else one made for this start)")
    serve.add_argument("--simulated", action="store_true",
                       help="a simulated camera and simulated Fluigent instruments: no hardware is touched")
    serve.add_argument("--temp", action="store_true",
                       help="a fresh temporary home, deleted when the kernel stops: nothing is kept (not with --home)")
    serve.add_argument("--gui-port", type=int, default=ANALYZE_PORT,
                       help="the analyze page's port with --gui analyze (default: 8080)")
    serve.add_argument("--data", help=DATA_HELP)

    control = sub.add_parser("control", help="admet serve --gui control: the control window, which drives the rig")
    control.add_argument("--home", help=HOME_HELP)

    analyze = sub.add_parser(
        "analyze", help="admet serve --gui analyze: the analyze page over the network; it reads recorded data"
    )
    analyze.add_argument("--host", default="0.0.0.0", help=HOST_HELP)
    analyze.add_argument("--port", type=int, default=ANALYZE_PORT, help="the page's port (default: 8080)")
    analyze.add_argument("--data", help=DATA_HELP)
    analyze.add_argument("--home", help=HOME_HELP)

    sdk = sub.add_parser(
        "install-sdk", help="download Fluigent's SDK from its official GitHub into ADMET's vendor folder"
    )
    sdk.add_argument("--version", help="an fgt-SDK release tag (default: the one ADMET is tested with)")
    sdk.add_argument("--force", action="store_true", help="replace an SDK already there")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "control":
        return main(["serve", "--gui", "control", *_given("--home", args.home)])

    if args.command == "analyze":
        return main(["serve", "--gui", "analyze", "--host", args.host, "--gui-port", str(args.port),
                     *_given("--data", args.data), *_given("--home", args.home)])

    if args.command == "install-sdk":
        from admet.engines.acquisition.fluidics.sdk import FLUIGENT_SDK_VERSION, install_sdk

        version = args.version or FLUIGENT_SDK_VERSION
        try:
            path = install_sdk(version, force=args.force)
        except Exception as exc:
            print(f"Could not install the Fluigent SDK {version}: {exc}", file=sys.stderr)
            return 1
        print(f"Fluigent SDK {version} installed in {path}")
        return 0

    if args.temp and args.home:
        parser.error("--temp makes its own home: leave out --home")
    return run_serve(args)


def _given(flag: str, value: str | None) -> list[str]:
    return [flag, value] if value else []


def run_serve(args: argparse.Namespace) -> int:
    import importlib.util
    import os
    import signal

    from admet.agent import remove_temp_home, seed_simulated_rig, temp_home
    from admet.core.home import AdmetHome

    if args.gui:
        module, extra = GUI_EXTRAS[args.gui]
        if importlib.util.find_spec(module) is None:
            print(f"--gui {args.gui} needs the {extra} extra: uv sync --extra {extra}", file=sys.stderr)
            return 2
    if not args.temp:
        return _serve(args, AdmetHome.resolve(args.home).ensure())
    home = AdmetHome(temp_home()).ensure()
    terminate = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))     # a kill goes through the clean-up too
    try:
        if args.simulated:
            seed_simulated_rig(home)
        return _serve(args, home)
    finally:
        signal.signal(signal.SIGTERM, terminate)
        remove_temp_home(home.root)
        print(f"temporary home {home.root} deleted" if not os.path.exists(home.root)
              else f"temporary home {home.root} could not be deleted in full")


def _serve(args: argparse.Namespace, home: Any) -> int:
    """The kernel on HOME: its threads and HTTP started, the front of --gui run in this thread until it ends."""
    import os
    import secrets
    import threading

    from admet.agent import Agent, log_to_file, quick_edit_off, serve

    token = args.token or os.environ.get("ADMET_AGENT_TOKEN", "")
    made = "" if token else secrets.token_urlsafe(12)
    log_file = log_to_file(home.root)
    try:
        agent = Agent(home, token or made, simulated=args.simulated)
    except ValueError as exc:
        print(f"Could not start admet serve: {exc}", file=sys.stderr)
        return 2
    if quick_edit_off():
        print("QuickEdit is off in this console: a click in it no longer pauses the kernel")
    try:
        server = serve(agent, args.host, args.port)
    except OSError as exc:
        print(f"Could not listen on {args.host}:{args.port} ({exc.strerror or exc}): another admet serve here? "
              "--port picks another port", file=sys.stderr)
        return 2
    _banner(args, agent, home, log_file, made)
    if sys.stdin is not None and sys.stdin.isatty():
        threading.Thread(target=agent.read_console, args=(sys.stdin.readline,), name="AgentStdin", daemon=True).start()
        print("type help here for the kernel's commands")
    try:
        return _front(args, agent, home)
    except KeyboardInterrupt:
        return 0
    finally:
        agent.estop("admet serve stopped")
        agent.stop()
        server.shutdown()


def _banner(args: argparse.Namespace, agent: Any, home: Any, log_file: Any, made_token: str) -> None:
    """What this kernel serves, where it works, where it listens and what is attached: nothing left to guess."""
    if args.simulated:
        serves = "rig, SIMULATED: a simulated camera and simulated Fluigent instruments, no hardware is used"
    elif found := instruments(agent.service):
        serves = "rig: " + ", ".join(found)
    else:
        serves = "analysis only (no instruments): jobs that need the rig fail, recorded videos are analysed"
    gui = {"control": "control window, on this kernel's service; closing it stops the kernel",
           "analyze": f"analyze page on http://{args.host}:{args.gui_port}",
           None: "none (--gui control or --gui analyze attaches one)"}[args.gui]
    limits = ", ".join(f"{name} {value:g} µL" for name, value in agent.budget.limits.items())
    print("admet serve")
    print(f"  serves   {serves}")
    print(f"  home     {home.root}" + (" (temporary: deleted when the kernel stops, nothing is kept)" if args.temp else ""))
    print(f"  http     http://{args.host}:{args.port}"
          + (f" (token made for this start: {made_token}; --token or $ADMET_AGENT_TOKEN chooses it)" if made_token else ""))
    print(f"  gui      {gui}")
    print(f"  log      {log_file}")
    print(f"  budget   {limits} (set budget in the console changes it)")
    print("Ctrl+C stops it")


def instruments(service: Any) -> list[str]:
    """The instruments there to open, named: Basler cameras and Fluigent instruments; nothing is opened or held."""
    engine = service.engine("acquisition")
    found = []
    with contextlib.suppress(Exception):
        if cameras := engine.camera.preflight().camera_count:
            found.append(f"{cameras} Basler camera(s)")
    with contextlib.suppress(Exception):
        if fluigent := len(engine.hardware.detect_instruments()):
            found.append(f"{fluigent} Fluigent instrument(s)")
    return found


def _front(args: argparse.Namespace, agent: Any, home: Any) -> int:
    """What the main thread runs while the kernel serves: the control window, the analyze page, or a wait for Ctrl+C."""
    if args.gui == "control":
        from admet.ui.app import run_desktop

        return run_desktop(agent.service, simulated=args.simulated)
    if args.gui == "analyze":
        return run_analyze_server(args.host, args.gui_port, data=args.data, home=str(home.root))
    import time

    while True:
        time.sleep(1)


def analyze_registry(home: str | None = None, data: str | None = None):
    """The registry of the home's analyze room. It watches the home's data folder from the start, what the
    rig records, and any other folder given; both are scanned for videos that arrived since."""
    from admet.core.home import AdmetHome
    from admet.core.registry import Registry

    resolved = AdmetHome.resolve(home).ensure()
    store = Registry(resolved.analyze_dir)
    store.add_root(resolved.data_dir)
    store.scan(resolved.data_dir)
    if data:
        store.add_root(data)
        store.scan(data)
    return store


def run_analyze_server(host: str, port: int, *, data: str | None = None, home: str | None = None) -> int:
    """One server for every browser that connects; each visit gets its own view of one registry."""
    from nicegui import ui

    from admet.engines import create_engine_registry
    from admet.ui.analyze import render_workflow
    from admet.ui.web_quirks import quiet_aborted_requests
    from admet.workflows import create_analyze_workflow

    quiet_aborted_requests()
    store = analyze_registry(home, data)
    registry = create_engine_registry("analyze")

    def root() -> None:
        workflow = create_analyze_workflow()
        render_workflow(workflow, workflow.initial_state(), registry=registry, store=store)

    try:
        ui.run(root=root, host=host, port=port, reload=False, show=False, title="admet analyze")
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Ctrl+C is how the server is meant to be stopped, not a failure.
        pass
    _finish_running_analyses()
    print("admet analyze stopped")
    return 0


def _finish_running_analyses() -> None:
    """Let analyses that are running finish their current file and save, before the process ends.

    A second Ctrl+C stops them at once; files already finished are still saved.
    """
    import time

    from admet.workflows import analyze_process
    from admet.workflows.analyze_runner import SHUTDOWN, running_batches

    def running() -> int:
        return running_batches() + analyze_process.live()

    SHUTDOWN.after_file.set()
    analyze_process.stop_all()
    if not running():
        return
    print(f"waiting for {running()} running analysis to finish its current file and save; "
          "Ctrl+C again to stop now")
    while running():
        try:
            time.sleep(0.2)
            analyze_process.stop_all(now=SHUTDOWN.now.is_set())   # polls them too
        except KeyboardInterrupt:
            if SHUTDOWN.now.is_set():
                raise
            SHUTDOWN.now.set()
            analyze_process.stop_all(now=True)
            print("stopping now; saving the files already finished")


if __name__ == "__main__":
    raise SystemExit(main())
