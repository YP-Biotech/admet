"""The admet command: serve the kernel, with the control window or the analyze page on it; exec, every
registered command as a one shot on a kernel over HTTP (--rig) or on one started in this process;
install the SDK."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

SERVE_PORT = 8765
ANALYZE_PORT = 8080
GUI_EXTRAS = {"control": ("PySide6", "control"), "analyze": ("nicegui", "analyze")}   # --gui: its module, its extra
HOME_HELP = "the folder the kernel works in: admet.db, runs/, jobs/, logs/ (default: ADMET_HOME or ~/.admet)"
HOST_HELP = "the network interface HTTP listens on: 127.0.0.1 for this machine only, 0.0.0.0 for the network (default)"
JOBS_ROOT = "rig_jobs"                            # where a one shot keeps the jobs' files, by session
CLIENT_COMMANDS = ("fetch",)            # one shots of the client alone, beside the registered commands


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="admet", description="ADMET: the kernel that drives the rig and analyses its runs. admet serve runs it; "
                                  "admet exec runs one of its commands on a kernel: the one at --rig (or $ADMET_RIG_URL), "
                                  "else one started in this process for the call.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    serve = sub.add_parser(
        "serve", help="run the kernel: its console, HTTP for other computers, the jobs and the analysis",
        description="Runs the kernel. With a camera and fluidics, or --simulated, the rig's commands are available; "
                    "without, it is an analysis service. A job sent over HTTP is a registered command with its "
                    "arguments, or a Python script run with the rig's ADMET service; every request needs the token. "
                    "Nothing about a run is an option here. --gui opens the control window or the analyze page "
                    "beside it, in this process.")
    serve.add_argument("--gui", choices=("control", "analyze"),
                       help="a window on the kernel: the control window (Qt), or the analyze page on --analyze-port")
    serve.add_argument("--home", help=HOME_HELP)
    serve.add_argument("--host", default="0.0.0.0", help=HOST_HELP)
    serve.add_argument("--port", type=int, default=SERVE_PORT, help="the kernel's HTTP port (default: 8765)")
    serve.add_argument("--token", help="the token every HTTP request must carry (default: $ADMET_AGENT_TOKEN, "
                                       "else one made for this start)")
    serve.add_argument("--simulated", action="store_true",
                       help="a simulated camera and simulated Fluigent instruments: no hardware is touched")
    serve.add_argument("--temp", action="store_true",
                       help="a fresh temporary home, deleted when the kernel stops: nothing is kept (not with --home)")
    serve.add_argument("--analyze-port", type=int, default=ANALYZE_PORT,
                       help="the analyze page's port with --gui analyze (default: 8080)")

    control = sub.add_parser("control", help="admet serve --gui control: the control window, which drives the rig")
    control.add_argument("--home", help=HOME_HELP)

    analyze = sub.add_parser(
        "analyze", help="admet serve --gui analyze: the analyze page over the network; it reads recorded data"
    )
    analyze.add_argument("--host", default="0.0.0.0", help=HOST_HELP)
    analyze.add_argument("--port", type=int, default=ANALYZE_PORT, help="the page's port (default: 8080)")
    analyze.add_argument("--home", help=HOME_HELP)

    sdk = sub.add_parser(
        "install-sdk", help="download Fluigent's SDK from its official GitHub into ADMET's vendor folder"
    )
    sdk.add_argument("--version", help="an fgt-SDK release tag (default: the one ADMET is tested with)")
    sdk.add_argument("--force", action="store_true", help="replace an SDK already there")

    one_shot = sub.add_parser(
        "exec", help="a command on a kernel: the one at --rig ($ADMET_RIG_URL), else one started here for the call",
        description="Runs one of the kernel's commands as a one shot. With --rig URL (or $ADMET_RIG_URL and "
                    "$ADMET_RIG_TOKEN) it goes to that kernel over HTTP: a job is submitted, its output streamed and "
                    "its delivery received into rig_jobs/, an ADMET home (jobs/, runs/, analyze/), by job id; a service command prints its "
                    "answer. Without --rig a kernel is started in this process on --home for the call; the rig's "
                    "commands then need instruments or --simulated. COMMAND --help gives a command's options.")
    add_command_parsers(one_shot.add_subparsers(dest="exec_command", required=True, metavar="COMMAND"))
    return parser


def add_command_parsers(sub: Any) -> None:
    """Every registered command as a subcommand of exec with the client's options, and fetch and session."""
    from admet.kernel import commands

    for found in commands.commands():
        parser = found.add_parser(sub, help=found.help + (f" (needs the {found.needs})" if found.needs else ""))
        _client_options(parser, job=found.job)
    fetch = sub.add_parser("fetch", help="download a job's files (report2.png, tracks.csv, analysis.json, ...)")
    fetch.add_argument("job", metavar="JOB", help="the job's id")
    fetch.add_argument("--videos", action="store_true", help="the recordings' videos in the delivery too")
    _client_options(fetch, out=True)


def _client_options(parser: argparse.ArgumentParser, *, job: bool = False, out: bool = False) -> None:
    group = parser.add_argument_group("the kernel it runs on")
    group.add_argument("--rig", metavar="URL",
                       help="the kernel's address, http://<rig ip>:8765 (default: $ADMET_RIG_URL; without either, "
                            "a kernel in this process runs the command)")
    group.add_argument("--token", help="the kernel's token (default: $ADMET_RIG_TOKEN)")
    group.add_argument("--home", help=f"for a kernel in this process: {HOME_HELP}")
    if job:
        group.add_argument("--wait-analysis", action="store_true",
                           help="stay until the rig has measured the recordings and receive the delivery now "
                                "(else: admet exec fetch JOB later)")
        group.add_argument("--videos", action="store_true", help="the recordings' videos in the delivery too")
        group.add_argument("--return-to", metavar="URL", help="submit and disconnect; the rig pushes the delivery "
                           "to this ADMET kernel once measured (its token from ADMET_RETURN_TOKEN)")
        group.add_argument("--simulated", action="store_true",
                           help="for a kernel in this process: a simulated camera and fluidics, no hardware")
        group.add_argument("--name", default="", help="the job's display name (default: the command)")
    if job or out:
        group.add_argument("--out", type=Path, default=Path(JOBS_ROOT),
                           help=f"the ADMET home for delivered jobs and runs (default {JOBS_ROOT})")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "control":
        return main(["serve", "--gui", "control", *_given("--home", args.home)])

    if args.command == "analyze":
        return main(["serve", "--gui", "analyze", "--host", args.host, "--analyze-port", str(args.port),
                     *_given("--home", args.home)])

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

    if args.command == "exec":
        return run_command(args)

    if args.temp and args.home:
        parser.error("--temp makes its own home: leave out --home")
    return run_serve(args)


def _given(flag: str, value: str | None) -> list[str]:
    return [flag, value] if value else []


# -- one shots -------------------------------------------------------------------------------------
def run_command(args: argparse.Namespace) -> int:
    """admet exec: ARGS's command on the kernel at --rig ($ADMET_RIG_URL), else on one started here for the call."""
    from admet.kernel import client

    url = args.rig or os.environ.get(client.ENV_URL, "")
    try:
        if getattr(args, "return_to", None) and not url:
            raise client.RigError("--return-to requires --rig or ADMET_RIG_URL")
        if url:
            return _on(args, client.Rig.from_env(url, args.token))
        return _local(args)
    except client.RigError as exc:
        print(exc, file=sys.stderr)
        return 1


def _on(args: argparse.Namespace, rig: Any, *, local: bool = False) -> int:
    """ARGS's command sent to RIG: a job followed and its files fetched, or a service command's lines."""
    from admet.kernel import client, commands

    if args.exec_command == "fetch":
        client.fetch(rig, args.job, args.out, videos=args.videos)
        return 0
    found = commands.get(args.exec_command)
    given = found.given(args)
    if not found.job:
        result = rig.call("POST", f"/commands/{found.name}", {"args": given})
        for line in found.show(result) if found.show is not None else [json.dumps(result, indent=1)]:
            print(line)
        return 0
    name = args.name or _job_name(found, given)
    if found.name == "run":
        body = {"script": str(given["script"]), "name": name, "keep_video": bool(given.get("keep_video"))}
    else:
        body = {"command": found.name, "args": given, "name": name}
    if args.return_to:
        token = os.environ.get("ADMET_RETURN_TOKEN")
        if not token:
            raise client.RigError("--return-to requires the receiver token in ADMET_RETURN_TOKEN")
        body["return_to"] = {"url": args.return_to, "token": token, "videos": bool(args.videos)}
    job = rig.call("POST", "/jobs", body)["id"]
    if args.return_to:
        print(f"Submitted job {job}. Delivery to {args.return_to} after analysis.")
        return 0
    state = client.follow(rig, job, args.out, name, local=local, wait=args.wait_analysis, videos=args.videos)
    return 0 if state["state"] == "done" else 1


def _job_name(found: Any, given: dict[str, Any]) -> str:
    """The command's name, or the script's stem for run."""
    path = getattr(given.get("script"), "path", "") if found.name == "run" else ""
    return Path(path).stem if path else found.name


def _local(args: argparse.Namespace) -> int:
    """ARGS's command on a kernel started in this process on the home, served on a loopback port for the
    call, its console quiet (the job's output is shown by the client) but for Enter to a waiting job."""
    import secrets
    import threading

    from admet.agent import Agent, Console, console_to, log_to_file, serve
    from admet.core.home import AdmetHome
    from admet.kernel import client

    home = AdmetHome.resolve(args.home).ensure()
    log_to_file(home.root)
    simulated = bool(getattr(args, "simulated", False))
    token = secrets.token_urlsafe(12)
    agent = Agent(home, token, simulated=simulated)
    if not simulated:
        agent.rig = bool(instruments(agent.service))
    quiet = open(os.devnull, "w")
    before = console_to(Console(quiet))
    server = serve(agent, "127.0.0.1", 0)
    print(f"kernel in this process: {'rig, SIMULATED' if simulated else 'rig' if agent.rig else 'analysis only'}, "
          f"home {home.root}")
    if sys.stdin is not None and sys.stdin.isatty():
        threading.Thread(target=agent.read_console, args=(sys.stdin.readline,), name="AgentStdin", daemon=True).start()
    try:
        return _on(args, client.Rig(f"http://127.0.0.1:{server.server_address[1]}", token), local=True)
    except KeyboardInterrupt:
        agent.estop("admet stopped")
        return 1
    finally:
        agent.stop()
        server.shutdown()
        console_to(before)
        quiet.close()


# -- admet serve -----------------------------------------------------------------------------------
def run_serve(args: argparse.Namespace) -> int:
    import importlib.util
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
    found = [] if args.simulated else instruments(agent.service)
    agent.rig = args.simulated or bool(found)
    if quick_edit_off():
        print("QuickEdit is off in this console: a click in it no longer pauses the kernel")
    try:
        server = serve(agent, args.host, args.port)
    except OSError as exc:
        print(f"Could not listen on {args.host}:{args.port} ({exc.strerror or exc}): another admet serve here? "
              "--port picks another port", file=sys.stderr)
        return 2
    _banner(args, agent, home, log_file, made, found)
    host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    live_url = f"http://{host}:{server.server_address[1]}/live"
    print(f"  live     {live_url}")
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


def _banner(args: argparse.Namespace, agent: Any, home: Any, log_file: Any, made_token: str, found: list[str]) -> None:
    """What this kernel serves, where it works, where it listens and what is attached: nothing left to guess."""
    if args.simulated:
        serves = "rig, SIMULATED: a simulated camera and simulated Fluigent instruments, no hardware is used"
    elif found:
        serves = "rig: " + ", ".join(found)
    else:
        serves = "analysis only (no instruments): the rig's commands are refused, recorded videos are analysed"
    gui = {"control": "control window, on this kernel's service; closing it stops the kernel",
           "analyze": f"analyze page on http://{args.host}:{args.analyze_port}",
           None: "none (--gui control or --gui analyze attaches one)"}[args.gui]
    limits = ", ".join(f"{name} {value:g} µL" for name, value in agent.budget.limits.items())
    print("admet serve")
    print(f"  serves   {serves}")
    print(f"  home     {home.root}" + (" (temporary: deleted when the kernel stops, nothing is kept)" if args.temp else ""))
    print(f"  http     http://{args.host}:{args.port}"
          + (f" (token made for this start: {made_token}; --token or $ADMET_AGENT_TOKEN chooses it)" if made_token else ""))
    print(f"  gui      {gui}")
    print(f"  log      {log_file}")
    print(f"  budget   {limits} (from {agent.budget.source}; setup sets it)")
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
        return run_analyze_server(args.host, args.analyze_port, home=str(home.root))
    import time

    while True:
        time.sleep(1)


def analyze_registry(home: str | None = None, data: str | None = None):
    """The registry of the home's analyze room. It watches the home's runs folder from the start, what the
    rig records, and any other folder given; both are scanned for videos that arrived since."""
    from admet.core.home import AdmetHome
    from admet.core.registry import Registry

    resolved = AdmetHome.resolve(home).ensure()
    store = Registry(resolved.analyze_dir)
    store.add_root(resolved.runs_dir)
    store.scan(resolved.runs_dir)
    if data:
        store.add_root(data)
        store.scan(data)
    return store


def run_analyze_server(host: str, port: int, *, home: str | None = None) -> int:
    """One server for every browser that connects; each visit gets its own view of the home's registry."""
    from nicegui import ui

    from admet.engines import create_engine_registry
    from admet.ui.analyze import render_workflow
    from admet.ui.web_quirks import quiet_aborted_requests
    from admet.workflows import create_analyze_workflow

    quiet_aborted_requests()
    store = analyze_registry(home)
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
