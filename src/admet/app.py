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
    agent.add_argument("--budget", default="", help="the reservoirs as refilled, µL each channel may deliver, e.g. oil=4000,m1=700,m2=700; "
                            "starts the count over. Left out, the agent carries on from the budget it kept")
    agent.add_argument("--keep-videos", action="store_true", help="keep each video beside its frame grid")

    bench = sub.add_parser(
        "bench", help="put the rig through its paces and report each check as a pass or a fail",
        description="Targets: camera (frames lost at each hand-over, disk speed), fluidics (a profile of setpoints "
                    "through the protocol engine: telemetry gaps, settling, accuracy, steadiness), sync (both at once, "
                    "every step recording: frames, videos, telemetry, live QC), soak (sync set after set for --minutes). "
                    "Default: all.")
    bench.add_argument("targets", nargs="*", default=[], metavar="TARGET",
                       help="camera, fluidics, sync, soak or all (default all)")
    bench.add_argument("--home", help="the home whose rig settings the bench uses and where its report is kept")
    bench.add_argument("--yes", action="store_true", help="drive real hardware without asking first")
    fluid = bench.add_argument_group("fluidics")
    fluid.add_argument("--simulated", action="store_true", help="a simulated Fluigent instead of the real one")
    fluid.add_argument("--mode", choices=("pressure", "flow"), default="pressure",
                       help="pressure needs no liquid moving (default); flow needs liquid flowing")
    fluid.add_argument("--levels", default="50,100,50",
                       help="the setpoints stepped through, mbar or µL/min, on every channel (default 50,100,50)")
    fluid.add_argument("--step-s", type=float, default=6.0, help="how long each level is held (default 6)")
    both = bench.add_argument_group("sync and soak")
    both.add_argument("--steps", type=int, default=3, help="recorded steps in a set (default 3)")
    both.add_argument("--record-s", type=float, default=20.0, help="how long each step records (default 20, 100 at most)")
    both.add_argument("--minutes", type=float, default=15.0, help="how long the soak goes on, sets back to back (default 15)")
    both.add_argument("--sets", type=int, help="run the soak for this many sets instead of --minutes")
    both.add_argument("--keep", action="store_true", help="keep the bench's runs and videos instead of removing them")
    bench.add_argument("--seconds", type=float, default=10.0, help="how long each camera stage records (default 10)")
    bench.add_argument("--out", help="the folder to write the test recordings in, on the disk recordings go to "
                                     "(default: the system's temporary folder); they are removed after")
    bench.add_argument("--stage", action="append", choices=("grab", "disk", "preview+qc"),
                       help="run only this stage; repeat for several (default: all three)")
    bench.add_argument("--width", type=int, default=320)
    bench.add_argument("--height", type=int, default=60)
    bench.add_argument("--offset-x", type=int, default=0)
    bench.add_argument("--offset-y", type=int, default=0)
    bench.add_argument("--exposure", type=float, default=59.0, help="µs")
    bench.add_argument("--gain", type=float, default=0.0)
    bench.add_argument("--fps", type=float, default=0.0, help="limit the camera to this rate; 0 runs it free")
    bench.add_argument("--camera", type=int, default=0, help="the camera's index")
    bench.add_argument("--disk-gb", type=float, default=4.0,
                       help="GB written to measure the disk's sustained speed in --out, then removed (0 skips it)")
    bench.add_argument("--model", action="store_true",
                       help="a camera modelled in software instead of the real one, at --fps (default 4032): "
                            "frames numbered and timed as the camera's, lost when Python falls a buffer behind")
    bench.add_argument("--model-video", help="frames for the modelled camera from this recording (default: drawn plugs)")
    bench.add_argument("--model-buffer", type=int, default=1000,
                       help="frames the modelled camera keeps for Python before it loses the oldest (default 1000)")
    bench.add_argument("--json", action="store_true", help="print the report as JSON")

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

    if args.command == "bench":
        return run_bench(args)

    if args.command == "agent":
        return run_agent(args)

    parser.error(f"unknown command {args.command!r}")
    return 2


def run_agent(args: argparse.Namespace) -> int:
    import os
    import time

    from admet.agent import Agent, parse_budget, serve
    from admet.core.home import AdmetHome

    token = args.token or os.environ.get("ADMET_AGENT_TOKEN", "")
    try:
        agent = Agent(AdmetHome.resolve(args.home).ensure(), token, parse_budget(args.budget),
                      keep_videos=args.keep_videos)
    except ValueError as exc:
        print(f"Could not start the agent: {exc}", file=sys.stderr)
        return 2
    server = serve(agent, args.host, args.port)
    limits = ", ".join(f"{name} {spent['left_ul']:g} of {spent['limit_ul']:g} µL left"
                       for name, spent in agent.budget.as_dict().items() if name != "tripped")
    print(f"admet agent on {args.host}:{args.port}; liquid budget {limits}; Ctrl+C stops it")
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


def run_bench(args: argparse.Namespace) -> int:
    from admet.core import bench
    from admet.core.home import AdmetHome

    unknown = sorted(set(args.targets) - {*bench.TARGETS, "all"})
    if unknown:
        print(f"No bench target {', '.join(unknown)}; the targets are {', '.join(bench.TARGETS)} and all", file=sys.stderr)
        return 2
    targets = list(bench.TARGETS) if not args.targets or "all" in args.targets else \
        [t for t in bench.TARGETS if t in args.targets]
    home = AdmetHome.resolve(args.home).ensure()
    report = bench.Report()
    try:
        levels = tuple(float(v) for v in args.levels.split(","))
    except ValueError:
        print("--levels is numbers joined by commas, e.g. 50,100,50", file=sys.stderr)
        return 2
    real = [t for t in targets if (t == "camera" and not args.model) or (t == "fluidics" and not args.simulated)
            or (t in ("sync", "soak") and not (args.model and args.simulated))]
    if real and not args.yes:
        plan = []
        if "camera" in real:
            plan.append("record with the camera")
        if "fluidics" in real:
            plan.append(f"set {args.mode} to {args.levels} {'mbar' if args.mode == 'pressure' else 'µL/min'} "
                        f"on channels 0–2, {args.step_s:g} s each")
        if {"sync", "soak"} & set(targets):
            plan.append(f"record and set pressure {args.levels} mbar on channels 0–2, {args.steps} steps of "
                        f"{args.record_s:g} s a set" + ((f", {args.sets} sets back to back" if args.sets else
                                                          f", sets back to back for {args.minutes:g} min") if "soak" in targets else ""))
        answer = input(f"The bench will {' and '.join(plan)}. Go on? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            return 1
    if "camera" in targets:
        try:
            results, check = _camera_bench(args)
        except Exception as exc:
            report.add(bench.Check("camera", "bench", "failed", "runs", False, str(exc)))
        else:
            report.add(*bench.camera_checks(results, check))
            source = "modelled" if args.model else "the rig's"
            report.notes.append(f"camera: {source}, {args.width}×{args.height}, {args.seconds:g} s a stage")
    if "fluidics" in targets:
        from admet.core.service import Admet

        root = bench.bench_home(home)
        profile = bench.FluidicsProfile(mode=args.mode, levels=levels, step_s=args.step_s)
        try:
            checks, run_id = bench.run_fluidics(Admet(home=root), profile, simulated=args.simulated)
            report.add(*checks)
            report.notes.append(f"fluidics: {'simulated' if args.simulated else 'the rig'}, {args.mode} "
                                f"{args.levels} {profile.unit}, {args.step_s:g} s a level")
        except Exception as exc:
            report.add(bench.Check("fluidics", "bench", "failed", "runs", False, str(exc)))
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)
    for target in ("sync", "soak"):
        if target in targets:
            _sync_bench(args, home, report, levels, soak=target == "soak")
    saved = report.save(home.root / "bench")
    if args.json:
        _print(report.as_dict())
    else:
        print("\n".join([*report.lines(), f"report kept in {saved}"]))
    return 0 if report.passed else 1


def _sync_bench(args: argparse.Namespace, home, report, levels: tuple[float, ...], *, soak: bool) -> None:
    """Sync once, or sets back to back for --minutes, in a home of the bench's own."""
    import shutil
    import threading
    import time

    from admet.core import bench
    from admet.core.service import Admet

    target = "soak" if soak else "sync"
    root = bench.bench_home(home, args.out)
    service = Admet(home=root)
    profile = bench.SyncProfile(steps=args.steps, step_s=min(args.record_s, 100.0), levels=levels)
    camera = {"camera_width": args.width, "camera_height": args.height, "camera_offset_x": args.offset_x,
              "camera_offset_y": args.offset_y, "camera_exposure_us": args.exposure, "camera_gain": args.gain,
              "camera_framerate_enabled": args.fps > 0, "camera_framerate_hz": args.fps or 30.0}
    sets, samples = [], []
    started = time.monotonic()
    try:
        fps = bench.connect_rig(service, simulated=args.simulated, camera_settings=camera,
                                model_fps=(args.fps or 4032.0) if args.model else 0.0)
        while True:
            record, rows, folder = bench.run_set(service, profile)
            checks = bench.sync_checks(record, rows, folder, profile, fps)
            sets.append(checks)
            samples.append((bench.process_memory_mb(), threading.active_count(),
                            shutil.disk_usage(root).free / 2**30))
            if not args.keep:
                shutil.rmtree(folder, ignore_errors=True)
            if not soak or (len(sets) >= args.sets if args.sets else time.monotonic() - started >= args.minutes * 60):
                break
            print(f"set {len(sets)}: {sum(c.passed for c in checks)} of {len(checks)} checks passed", flush=True)
    except Exception as exc:
        report.add(bench.Check(target, "bench", "failed", "runs", False, f"{type(exc).__name__}: {exc}"))
    finally:
        bench.disconnect_rig(service)
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    if soak:
        report.add(*bench.soak_checks(sets, samples, args.minutes * 60, time.monotonic() - started, args.sets))
    elif sets:
        report.add(*sets[0])
    source = "modelled camera" if args.model else "the rig's camera"
    fluigent = "a simulated" if args.simulated else "the rig's"
    report.notes.append(f"{target}: {source} at {fps if sets else 0:.0f} fps, "
                        f"{fluigent} Fluigent, {args.steps} steps of "
                        f"{profile.step_s:g} s a set" + (f", {len(sets)} sets" if soak else "")
                        + (f"; kept in {root}" if args.keep else ""))


def _camera_bench(args: argparse.Namespace):
    import tempfile
    from dataclasses import replace

    from admet.engines.acquisition.camera.bench import STAGES, bench, system_check

    settings = {"camera_index": args.camera, "camera_width": args.width, "camera_height": args.height,
                "camera_offset_x": args.offset_x, "camera_offset_y": args.offset_y,
                "camera_exposure_us": args.exposure, "camera_gain": args.gain,
                "camera_framerate_enabled": args.fps > 0, "camera_framerate_hz": args.fps or 30.0}
    controller = None
    if args.model:
        from admet.engines.acquisition.camera.model import ModelCamera, ModelController

        model = ModelCamera(args.fps or 4032.0, args.width, args.height, buffer_frames=args.model_buffer,
                            video=args.model_video)
        controller = ModelController(model)
        args.width, args.height = model.width, model.height
    frame_bytes = args.width * args.height
    # The disk first, while its cache holds nothing of the bench's own recordings.
    check = system_check(args.out or tempfile.gettempdir(), frame_bytes, 0.0, disk_gb=args.disk_gb)
    results = bench(settings, seconds=args.seconds, out_dir=args.out, stages=tuple(args.stage or STAGES),
                    controller=controller)
    fps = max((result.camera_fps for result in results), default=0.0)
    return results, replace(check, needed_mb_s=round(frame_bytes * fps / 2**20, 1))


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
