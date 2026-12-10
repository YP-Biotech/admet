"""Talk to `admet serve` on the rig: run a script there, follow it, fetch what it wrote.

    export ADMET_RIG_URL=http://192.168.1.50:8765 ADMET_RIG_TOKEN=...
    uv run python tools/rig.py session etrack            # a new session folder: rig_jobs/etrack_<time>/
    uv run python tools/rig.py run tools/newtest.py      # send, follow, download into the session's newtest_<id>/
    uv run python tools/rig.py stepped --pressures "790,410,520;790,360,470" --hold 10
    uv run python tools/rig.py stepped --flows "300,40,40" --hold 30 --method outline
    uv run python tools/rig.py wash                      # IPA, wait for empty tubes, dry, off
    uv run python tools/rig.py setup --session etrack    # the session: camera, priming, reference, rest
    uv run python tools/rig.py run-reference --hold 30   # the session's reference pressures, recorded
    uv run python tools/rig.py view --minutes 3          # rest, live window on the rig's screen
    uv run python tools/rig.py fetch JOB_ID --wait-analysis   # report2.png, tracks.csv, ... once measured in full
    uv run python tools/rig.py continue JOB_ID           # the person at the rig has done what it waits for
    uv run python tools/rig.py continue JOB_ID "37,25,40"   # ... with what they would type there
    uv run python tools/rig.py status
    uv run python tools/rig.py sessions --limit 5          # the session setups, newest first
    uv run python tools/rig.py cancel JOB_ID
    uv run python tools/rig.py estop
    uv run python tools/rig.py get runs/20261201_140000_x/run.db [OUT]

Each job's files go to rig_jobs/<session>_<time>/<name>_<job id>/: every setup starts a session
folder (named by --session), as does `session NAME`; rig_jobs/.current_session keeps the one later
jobs go into, and the first job without one starts session_<time>.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from admet.rig_commands import JOB_COMMANDS, add_job_commands, command_script


def call(method: str, path: str, body: dict | None = None, *, raw: bool = False):
    url = os.environ.get("ADMET_RIG_URL", "http://127.0.0.1:8765").rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {os.environ.get('ADMET_RIG_TOKEN', '')}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        sys.exit(f"{exc.code}: {exc.read().decode(errors='replace')}")
    return payload if raw else json.loads(payload)


CURRENT = ".current_session"               # in OUT: the path of the session folder jobs go into


def safe(name: str) -> str:
    """NAME as a folder name: letters, digits, '.', '-' and '_' only."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "job"


def new_session(out: Path, name: str, now: datetime | None = None) -> Path:
    """A new session folder OUT/<name>_<YYYYmmdd_HHMMSS>, now the current one."""
    folder = out / f"{safe(name)}_{now or datetime.now():%Y%m%d_%H%M%S}"
    folder.mkdir(parents=True, exist_ok=True)
    (out / CURRENT).write_text(str(folder.resolve()), encoding="utf-8")
    return folder


def current_session(out: Path, now: datetime | None = None) -> Path:
    """The session folder jobs go into: the one OUT/.current_session names, else a new session_<time>."""
    try:
        text = (out / CURRENT).read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if text and Path(text).is_dir():
        return Path(text)
    return new_session(out, "session", now)


def find_job(out: Path, job: str) -> Path | None:
    """The folder under OUT already holding JOB: OUT/<job> (the old flat layout) or a session's <name>_<job>."""
    if (out / job).is_dir():
        return out / job
    found = sorted(path for path in out.glob(f"*/*_{job}") if path.is_dir())
    return found[0] if found else None


def job_folder(out: Path, job: str, name: str) -> Path:
    """Where JOB's files go: its folder if one exists, else <name>_<job> in the current session's."""
    return find_job(out, job) or current_session(out) / f"{safe(name)}_{job}"


def job_name(args: argparse.Namespace) -> str:
    """--name, else the command's (the script's stem for run)."""
    if args.name:
        return args.name
    if args.command == "run":
        return args.script.stem
    return "reference" if args.command == "run-reference" else args.command


def run(script: str, name: str, out: Path) -> int:
    job = call("POST", "/jobs", {"script": script, "name": name})["id"]
    folder = job_folder(out, job, name)
    print(f"job {job}; files to {folder}", flush=True)
    shown, waiting = 0, ""
    while True:
        state = call("GET", f"/jobs/{job}?since={shown}")
        for line in state["output"]:
            print(line, flush=True)
        shown = state["output_count"]
        if state.get("waiting") and state["waiting"] != waiting:
            print(f">>> waiting at the rig: {state['waiting']}\n>>> Enter there, or: tools/rig.py continue {job}",
                  flush=True)
        waiting = state.get("waiting", "")
        if state["state"] in ("done", "failed", "cancelled"):
            break
        time.sleep(1)
    download(state, folder)
    print(f"{state['state']}: result {json.dumps(state['result'])}; files in {folder}")
    if state["error"]:
        print(state["error"], file=sys.stderr)
    unmeasured = unfinished(state)
    if unmeasured:
        print(f"full analysis pending for {', '.join(unmeasured)} (it runs while the rig is idle); "
              f"later: tools/rig.py fetch {job} --wait-analysis")
    return 0 if state["state"] == "done" else 1


def unfinished(state: dict) -> list[str]:
    """The job's videos whose full analysis is still to come."""
    return [name for name, entry in (state.get("analysis") or {}).items() if entry["state"] in ("pending", "running")]


def download(state: dict, folder: Path) -> Path:
    """The job's files and its job.json in FOLDER; the folder."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in state["files"]:
        (folder / name).write_bytes(call("GET", f"/jobs/{state['id']}/files/{name}", raw=True))
    (folder / "job.json").write_text(json.dumps(state, indent=1), encoding="utf-8")
    return folder


def fetch(job: str, out: Path, wait_analysis: bool) -> int:
    """Download a job's files; with WAIT_ANALYSIS, once the full analysis of its videos is over."""
    shown = ""
    while True:
        state = call("GET", f"/jobs/{job}")
        waiting = unfinished(state) if wait_analysis else []
        if not waiting:
            break
        entries = state["analysis"]
        line = "; ".join(f"{name} {entries[name]['state']} {entries[name]['progress']:g}%"
                         + (" (paused: a job runs)" if entries[name].get("paused") else "") for name in waiting)
        if line != shown:
            print(f"analysis: {line}", flush=True)
            shown = line
        time.sleep(5)
    folder = download(state, job_folder(out, job, state.get("name") or "job"))
    for name, entry in (state.get("analysis") or {}).items():
        done = f", {entry['droplets']} droplets in {entry['seconds']:g} s" if entry["state"] == "done" else ""
        print(f"analysis of {name}: {entry['state']}{done}" + (f": {entry['error']}" if entry.get("error") else ""))
    print(f"{len(state['files'])} files in {folder}")
    return 0


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("script", type=Path)
    commands = add_job_commands(sub)
    for command in (r, *commands):
        command.add_argument("--name", default="", help="the job's name and its folder's (default: the command)")
        command.add_argument("--out", type=Path, default=Path("rig_jobs"))
    next(c for c in commands if c.prog.endswith(" setup")).add_argument(
        "--session", default="session", help="the new session folder's name (default: session)")
    o = sub.add_parser("session", help="start a new session folder the jobs after it go into")
    o.add_argument("session_name", metavar="NAME")
    o.add_argument("--out", type=Path, default=Path("rig_jobs"))
    f = sub.add_parser("fetch", help="download a job's files (report2.png, tracks.csv, analysis.json, ...)")
    f.add_argument("job")
    f.add_argument("--out", type=Path, default=Path("rig_jobs"))
    f.add_argument("--wait-analysis", action="store_true", help="first wait until the full analysis of its videos is over")
    n = sub.add_parser("continue", help="the person at the rig has done what the job waits for")
    n.add_argument("job")
    n.add_argument("text", nargs="?", default="", help="what the person would type at the rig")
    sub.add_parser("status")
    e = sub.add_parser("sessions", help="the session setups kept on the rig, newest first")
    e.add_argument("--limit", type=int, default=10)
    sub.add_parser("estop")
    c = sub.add_parser("cancel")
    c.add_argument("job")
    g = sub.add_parser("get")
    g.add_argument("path")
    g.add_argument("out", nargs="?")
    return parser


def main() -> int:
    args = parser().parse_args()
    if args.command == "session":
        print(f"session folder {new_session(args.out, args.session_name)}")
        return 0
    if args.command == "run":
        return run(args.script.read_text(encoding="utf-8"), job_name(args), args.out)
    if args.command in JOB_COMMANDS:
        try:
            script = command_script(args.command, args)
        except ValueError as exc:
            sys.exit(str(exc))
        if args.command == "setup":
            print(f"session folder {new_session(args.out, args.session)}")
        return run(script, job_name(args), args.out)
    if args.command == "fetch":
        return fetch(args.job, args.out, args.wait_analysis)
    if args.command == "continue":
        print(json.dumps(call("POST", f"/jobs/{args.job}/continue", {"text": args.text}), indent=1))
    elif args.command == "sessions":
        for found in call("GET", f"/sessions?limit={args.limit}"):
            print(f"{found['id']:>4} {found['started_at']} {found['state']:<9} job {found['job_id']}  "
                  f"reference {found['reference_pressures']} mbar  rest {found['rest_final']} mbar"
                  + (f"  ({found['notes']})" if found.get("notes") else ""))
    elif args.command == "status":
        print(json.dumps(call("GET", "/status"), indent=1))
    elif args.command == "estop":
        print(json.dumps(call("POST", "/estop", {}), indent=1))
    elif args.command == "cancel":
        print(json.dumps(call("POST", f"/jobs/{args.job}/cancel", {}), indent=1))
    elif args.command == "get":
        data = call("GET", f"/data/{args.path}", raw=True)
        if args.out:
            Path(args.out).write_bytes(data)
        else:
            sys.stdout.write(data.decode(errors="replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
