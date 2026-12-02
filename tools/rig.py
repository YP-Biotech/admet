"""Talk to `admet agent` on the rig: run a script there, follow it, fetch what it wrote.

    export ADMET_RIG_URL=http://192.168.1.50:8765 ADMET_RIG_TOKEN=...
    uv run python tools/rig.py run tools/newtest.py      # send, follow, download into rig_jobs/<id>/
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


def run(script: Path, name: str, out: Path) -> int:
    job = call("POST", "/jobs", {"script": script.read_text(encoding="utf-8"), "name": name or script.stem})["id"]
    print(f"job {job}", flush=True)
    shown = 0
    while True:
        state = call("GET", f"/jobs/{job}?since={shown}")
        for line in state["output"]:
            print(line, flush=True)
        shown = state["output_count"]
        if state["state"] in ("done", "failed", "cancelled"):
            break
        time.sleep(1)
    folder = out / job
    folder.mkdir(parents=True, exist_ok=True)
    for name in state["files"]:
        (folder / name).write_bytes(call("GET", f"/jobs/{job}/files/{name}", raw=True))
    for grid in state["thumbnails"]:
        (folder / Path(grid).name).write_bytes(call("GET", f"/data/{grid}", raw=True))
    (folder / "job.json").write_text(json.dumps(state, indent=1), encoding="utf-8")
    print(f"{state['state']}: result {json.dumps(state['result'])}; files in {folder}")
    if state["error"]:
        print(state["error"], file=sys.stderr)
    return 0 if state["state"] == "done" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("script", type=Path)
    r.add_argument("--name", default="")
    r.add_argument("--out", type=Path, default=Path("rig_jobs"))
    sub.add_parser("status")
    sub.add_parser("estop")
    c = sub.add_parser("cancel")
    c.add_argument("job")
    g = sub.add_parser("get")
    g.add_argument("path")
    g.add_argument("out", nargs="?")
    args = parser.parse_args()
    if args.command == "run":
        return run(args.script, args.name, args.out)
    if args.command == "status":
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
