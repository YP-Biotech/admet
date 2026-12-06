"""Launch the control desktop, serve project analysis, or describe the Python API."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="admet", description="ADMET desktop and instrument control")
    sub = parser.add_subparsers(dest="command", required=True)

    control = sub.add_parser("control", help="open the control desktop, which drives the rig")
    control.add_argument("--home", help="the admet home to use instead of ADMET_HOME or ~/.admet")

    analyze = sub.add_parser(
        "analyze", help="serve the analysis over the network; it reads recorded data and never drives the rig"
    )
    analyze.add_argument("--host", default="0.0.0.0", help="address to listen on (default: every interface)")
    analyze.add_argument("--port", type=int, default=8080)
    analyze.add_argument("--data", help="another folder of runs to watch beside the home's data folder, "
                                        "for example the export folder on the server")
    analyze.add_argument("--home", help="the admet home to use instead of ADMET_HOME or ~/.admet")

    describe = sub.add_parser(
        "describe", help="what exists: every operation, or one operation or engine"
    )
    describe.add_argument(
        "target",
        nargs="?",
        default="",
        help="an operation or engine id; omit for everything",
    )

    rig = sub.add_parser("rig", help="show the home's rig settings: where rig.json is and what it holds")
    rig.add_argument("--home", help="the admet home to use instead of ADMET_HOME or ~/.admet")

    export = sub.add_parser("export", help="put finished runs into one tar archive, each run's folder as the server "
                                           "takes it: its videos and its run.db")
    export.add_argument("--tar", required=True, metavar="FILE", help="the archive to write")
    export.add_argument("--run", action="append", metavar="RUN_ID", help="only this run; repeat for several")
    export.add_argument("--home", help="the admet home to use instead of ADMET_HOME or ~/.admet")

    export_run = sub.add_parser("export-run", help="write a run's record and timeline as run.json and run.csv")
    export_run.add_argument("run", help="the run folder, holding its run.db")
    export_run.add_argument("--into", help="the folder to write the two files in (default: the run folder)")

    sdk = sub.add_parser(
        "install-sdk", help="download Fluigent's SDK from its official GitHub into ADMET's vendor folder"
    )
    sdk.add_argument("--version", help="an fgt-SDK release tag (default: the one ADMET is tested with)")
    sdk.add_argument("--force", action="store_true", help="replace an SDK already there")

    agent = sub.add_parser(
        "agent", help="run the rig from another computer on the local network: scripts sent over HTTP run here",
        description="Serves the rig on the local network. Each job is a Python script run with the rig's ADMET "
                    "service; every request needs the token. The agent counts the liquid each channel delivers and "
                    "stops everything once a channel's budget is spent; each video a job records becomes a grid "
                    "of 64 frames and is removed.")
    agent.add_argument("--token", help="the token every request must carry (default: $ADMET_AGENT_TOKEN)")
    agent.add_argument("--host", default="0.0.0.0", help="the interface to listen on (default: every one)")
    agent.add_argument("--port", type=int, default=8765)
    agent.add_argument("--home", help="the home the agent runs on (default: ~/.admet)")
    agent.add_argument("--budget", default="", help="µL each channel may deliver, e.g. oil=4000,m1=700,m2=700 (the default)")
    agent.add_argument("--keep-videos", action="store_true", help="keep each video after its frame grid and full analysis")
    agent.add_argument("--simulated", action="store_true",
                       help="a simulated camera and simulated Fluigent instruments: no hardware is touched")
    agent.add_argument("--temp", action="store_true",
                       help="a fresh temporary home, deleted when the agent stops: nothing is kept (not with --home)")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "control":
        from admet.ui.app import main as desktop_main

        return desktop_main(["--home", args.home] if args.home else [])

    if args.command == "analyze":
        return run_analyze_server(args.host, args.port, data=args.data, home=args.home)

    if args.command == "describe":
        from admet.core.service import Admet

        return _attempt(lambda: Admet().describe(args.target))

    if args.command == "rig":
        return run_rig(home=args.home)

    if args.command == "export":
        from admet.core.export import ExportError, export_tar
        from admet.core.home import AdmetHome
        from admet.core.runs import RunStore

        home = AdmetHome.resolve(args.home).ensure()
        try:
            report = export_tar(RunStore(home.data_dir), args.tar, args.run)
        except ExportError as exc:
            print(f"Could not export: {exc}", file=sys.stderr)
            return 1
        print(f"{report['archive']}: {len(report['runs'])} run(s), {report['bytes'] / 2**20:.1f} MB")
        for run_id, why in sorted(report["skipped"].items()):
            print(f"  left out {run_id}: {why}")
        return 0

    if args.command == "export-run":
        from admet.core import rundb

        source = Path(args.run) / rundb.DB_NAME
        if not source.is_file():
            print(f"{args.run} has no {rundb.DB_NAME}", file=sys.stderr)
            return 1
        into = Path(args.into or args.run)
        into.mkdir(parents=True, exist_ok=True)
        rundb.export_json(source, into / "run.json")
        rows = rundb.export_csv(source, into / "run.csv")
        print(f"{into / 'run.json'} and {into / 'run.csv'} ({rows} timeline rows)")
        return 0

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

    if args.command == "agent":
        if args.temp and args.home:
            parser.error("--temp makes its own home: leave out --home")
        return run_agent(args)

    parser.error(f"unknown command {args.command!r}")
    return 2


def run_agent(args: argparse.Namespace) -> int:
    import os
    import signal

    from admet.agent import remove_temp_home, seed_simulated_rig, temp_home
    from admet.core.home import AdmetHome

    if not args.temp:
        return _serve_agent(args, AdmetHome.resolve(args.home).ensure())
    home = AdmetHome(temp_home()).ensure()
    terminate = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))     # a kill goes through the clean-up too
    try:
        if args.simulated:
            seed_simulated_rig(home)
        return _serve_agent(args, home)
    finally:
        signal.signal(signal.SIGTERM, terminate)
        remove_temp_home(home.root)
        print(f"temporary home {home.root} deleted" if not os.path.exists(home.root)
              else f"temporary home {home.root} could not be deleted in full")


def _serve_agent(args: argparse.Namespace, home: Any) -> int:
    import os
    import time

    from admet.agent import Agent, log_to_file, parse_budget, quick_edit_off, serve

    token = args.token or os.environ.get("ADMET_AGENT_TOKEN", "")
    log_file = log_to_file(home.root)
    try:
        agent = Agent(home, token, parse_budget(args.budget), keep_videos=args.keep_videos, simulated=args.simulated)
    except ValueError as exc:
        print(f"Could not start the agent: {exc}", file=sys.stderr)
        return 2
    if quick_edit_off():
        print("QuickEdit is off in this console: a click in it no longer pauses the agent")
    server = serve(agent, args.host, args.port)
    limits = ", ".join(f"{name} {value:g} µL" for name, value in agent.budget.limits.items())
    if args.simulated:
        print("=" * 72 + "\nSIMULATED: a simulated camera and simulated Fluigent instruments; no hardware is used\n"
              + "=" * 72)
    if args.temp:
        print(f"TEMPORARY home {home.root}: deleted when the agent stops, nothing is kept")
    print(f"admet agent on {args.host}:{args.port}; liquid budget {limits}; log in {log_file}; Ctrl+C stops it")
    if sys.stdin is not None and sys.stdin.isatty():
        import threading

        threading.Thread(target=agent.read_console, args=(sys.stdin.readline,), name="AgentStdin", daemon=True).start()
        print("type help here for the agent's commands")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        agent.estop("the agent stopped")
        agent.stop()
        server.shutdown()
    return 0


def run_rig(*, home: str | None = None) -> int:
    """The home's rig settings: where rig.json is, and each setting it keeps."""
    from admet.core.home import AdmetHome

    resolved = AdmetHome.resolve(home).ensure()
    rig = resolved.rig()
    print(f"rig: {resolved.rig_path}")
    for key in sorted(rig):
        value = rig[key]
        size = f"{len(value)} entries" if isinstance(value, (dict, list)) else str(value)
        print(f"  {key}: {size}")
    if not rig:
        print("  nothing kept yet")
    return 0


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


def _attempt(call: Any) -> int:
    """Run something that can refuse, and report the refusal as the answer."""
    try:
        return _print(call())
    except Exception as exc:
        print(
            json.dumps({"error": type(exc).__name__, "message": str(exc)}, indent=2),
            file=sys.stderr,
        )
        return 1


def _print(payload: Any) -> int:
    print(json.dumps(payload, default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
