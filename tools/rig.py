"""Talk to `admet agent` on the rig: run a script there, follow it, fetch what it wrote.

    export ADMET_RIG_URL=http://192.168.1.50:8765 ADMET_RIG_TOKEN=...
    uv run python tools/rig.py run tools/newtest.py      # send, follow, download into rig_jobs/<id>/
    uv run python tools/rig.py stepped --pressures "790,410,520;790,360,470" --hold 10
    uv run python tools/rig.py stepped --flows "300,40,40" --hold 30 --method outline
    uv run python tools/rig.py wash                      # IPA, wait for empty tubes, dry, off
    uv run python tools/rig.py setup --minutes 3         # rest, live window on the rig's screen
    uv run python tools/rig.py fetch JOB_ID --wait-analysis   # report2.png, tracks.csv, ... once measured in full
    uv run python tools/rig.py continue JOB_ID           # the person at the rig has done what it waits for
    uv run python tools/rig.py status
    uv run python tools/rig.py cancel JOB_ID
    uv run python tools/rig.py estop
    uv run python tools/rig.py get runs/20261201_140000_x/run.db [OUT]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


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


def triples(text: str) -> list[tuple[float, float, float]]:
    """Steps of three values from text like o,m1,m2;o,m1,m2."""
    steps = []
    for part in filter(None, (p.strip() for p in text.split(";"))):
        values = tuple(float(v) for v in part.split(","))
        if len(values) != 3:
            raise ValueError(f"a step is three values, oil,m1,m2, not {part!r}")
        steps.append(values)
    if not steps:
        raise ValueError("no steps given")
    return steps


def command_script(args: argparse.Namespace) -> str:
    """The one-line job a built-in command is."""
    if args.command == "stepped":
        mode, steps = ("flow", triples(args.flows)) if args.flows else ("pressure", triples(args.pressures))
        given = f"steps={steps!r}, mode={mode!r}, hold_s={args.hold!r}, qc_method={args.method!r}, label={args.label!r}"
        if args.no_record:
            given += ", record=False"
        return f"RESULT = rig.stepped({given})\n"
    if args.command == "wash":
        return (f"RESULT = rig.wash(ipa_flows={triples(args.ipa)[0]!r}, ipa_s={args.ipa_s!r}, "
                f"dry_pressures={triples(args.dry)[0]!r}, dry_s={args.dry_s!r})\n")
    if args.command == "setup":
        return f"RESULT = rig.setup(minutes={args.minutes!r}, qc_method={args.method!r})\n"
    raise ValueError(f"{args.command} is no built-in command")


def run(script: str, name: str, out: Path) -> int:
    job = call("POST", "/jobs", {"script": script, "name": name})["id"]
    print(f"job {job}", flush=True)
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
    folder = download(state, out)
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


def download(state: dict, out: Path) -> Path:
    """The job's files and its job.json in OUT/<job>; the folder."""
    folder = out / state["id"]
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
    folder = download(state, out)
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
    s = sub.add_parser("stepped", help="steps of three pressures or flows, one recording, back to rest")
    given = s.add_mutually_exclusive_group(required=True)
    given.add_argument("--pressures", help='mbar per step, oil,m1,m2: "790,410,520;790,360,470"')
    given.add_argument("--flows", help='uL/min per step, oil,m1,m2: "300,40,40;300,60,60"')
    s.add_argument("--hold", type=float, default=10.0, help="s each step is held (default 10)")
    s.add_argument("--method", default="caps", choices=("caps", "outline"), help="live QC method (default caps)")
    s.add_argument("--label", default="stepped", help="the recording's label")
    s.add_argument("--no-record", action="store_true", help="no camera, no recording")
    w = sub.add_parser("wash", help="IPA, wait for empty tubes, air to dry, then every channel at 0")
    w.add_argument("--ipa", default="300,80,80", help="IPA flows, uL/min, oil,m1,m2 (default 300,80,80)")
    w.add_argument("--ipa-s", type=float, default=60.0, help="s of IPA (default 60)")
    w.add_argument("--dry", default="2000,2000,2000", help="drying pressures, mbar (default 2000,2000,2000)")
    w.add_argument("--dry-s", type=float, default=120.0, help="s of drying (default 120)")
    u = sub.add_parser("setup", help="the chip at rest and a live window on the rig's screen")
    u.add_argument("--minutes", type=float, default=3.0)
    u.add_argument("--method", default="caps", choices=("caps", "outline"))
    for command in (r, s, w, u):
        command.add_argument("--name", default="")
        command.add_argument("--out", type=Path, default=Path("rig_jobs"))
    f = sub.add_parser("fetch", help="download a job's files (report2.png, tracks.csv, analysis.json, ...)")
    f.add_argument("job")
    f.add_argument("--out", type=Path, default=Path("rig_jobs"))
    f.add_argument("--wait-analysis", action="store_true", help="first wait until the full analysis of its videos is over")
    n = sub.add_parser("continue", help="the person at the rig has done what the job waits for")
    n.add_argument("job")
    sub.add_parser("status")
    sub.add_parser("estop")
    c = sub.add_parser("cancel")
    c.add_argument("job")
    g = sub.add_parser("get")
    g.add_argument("path")
    g.add_argument("out", nargs="?")
    return parser


def main() -> int:
    args = parser().parse_args()
    if args.command == "run":
        return run(args.script.read_text(encoding="utf-8"), args.name or args.script.stem, args.out)
    if args.command in ("stepped", "wash", "setup"):
        try:
            script = command_script(args)
        except ValueError as exc:
            sys.exit(str(exc))
        return run(script, args.name or args.command, args.out)
    if args.command == "fetch":
        return fetch(args.job, args.out, args.wait_analysis)
    if args.command == "continue":
        print(json.dumps(call("POST", f"/jobs/{args.job}/continue", {}), indent=1))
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
