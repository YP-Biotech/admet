"""The one-shot client: ``admet exec <command> --rig URL`` sends a command to a kernel over HTTP, follows
its output, waits and fetches its files; without ``--rig`` the command runs on a kernel started in
this process for the call.

Each job's files go to ``rig_jobs/<session>_<YYYYmmdd_HHMMSS>/<name>_<job id>/``: ``setup`` and
``admet exec session NAME`` start a session folder, ``rig_jobs/.current_session`` keeps the one later
jobs go into, and the first job without one starts ``session_<time>``. ``fetch`` finds a job's folder
wherever it already is under the root (the old flat ``rig_jobs/<id>/`` too). The files a job lists
are its own (job.json, script.py, what its script wrote) and its run's (steps.json, data.csv, the
grids and reports, the full analysis), the kernel serving the run's from the run's folder.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

ENV_URL, ENV_TOKEN = "ADMET_RIG_URL", "ADMET_RIG_TOKEN"
CURRENT = ".current_session"               # in the root: the path of the session folder jobs go into
ENDED = ("done", "failed", "cancelled")


class RigError(Exception):
    """The kernel refused a request, or could not be reached."""


class Rig:
    """A kernel reached over HTTP with its token."""

    def __init__(self, url: str, token: str = "") -> None:
        self.url, self.token = url.rstrip("/"), token

    @classmethod
    def from_env(cls, url: str | None = None, token: str | None = None) -> Rig:
        return cls(url or os.environ.get(ENV_URL, ""), token if token is not None else os.environ.get(ENV_TOKEN, ""))

    def call(self, method: str, path: str, body: dict[str, Any] | None = None, *, raw: bool = False) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            text = exc.read().decode(errors="replace")
            try:
                text = json.loads(text).get("error", text)
            except ValueError:
                pass
            raise RigError(f"{exc.code}: {text}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise RigError(f"no kernel at {self.url}: {exc.reason if hasattr(exc, 'reason') else exc}") from None
        return payload if raw else json.loads(payload)


# -- the session folders on this computer -------------------------------------------------------------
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


# -- jobs over HTTP ------------------------------------------------------------------------------------
def follow(rig: Rig, job: str, out: Path, name: str, *, local: bool = False, write: Any = print) -> dict[str, Any]:
    """JOB's output as it comes, until it ends; its files into OUT's session folder; its last state.
    LOCAL when the kernel runs in this process: Enter answers a waiting job here."""
    folder = job_folder(out, job, name)
    write(f"job {job}; files to {folder}")
    shown, waiting = 0, ""
    while True:
        state = rig.call("GET", f"/jobs/{job}?since={shown}")
        for line in state["output"]:
            write(line)
        shown = state["output_count"]
        if state.get("waiting") and state["waiting"] != waiting:
            write(f">>> waiting: {state['waiting']}\n>>> " + ("press Enter here" if local else
                                                               f"Enter at the rig, or: admet exec continue {job}"))
        waiting = state.get("waiting", "")
        if state["state"] in ENDED:
            break
        time.sleep(1)
    download(rig, state, folder)
    write(f"{state['state']}: result {json.dumps(state['result'])}; files in {folder}")
    if state["error"]:
        write(state["error"])
    unmeasured = unfinished(state)
    if unmeasured:
        write(f"full analysis pending for {', '.join(unmeasured)}: " + (
            "a kernel serving this home measures it while idle" if local else
            f"it runs while the rig is idle; later: admet exec fetch {job} --wait-analysis"))
    return state


def unfinished(state: dict[str, Any]) -> list[str]:
    """The job's videos whose full analysis is still to come."""
    return [name for name, entry in (state.get("analysis") or {}).items() if entry["state"] in ("pending", "running")]


def download(rig: Rig, state: dict[str, Any], folder: Path) -> Path:
    """The job's files and its job.json in FOLDER; the folder."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in state["files"]:
        (folder / name).write_bytes(rig.call("GET", f"/jobs/{state['id']}/files/{name}", raw=True))
    (folder / "job.json").write_text(json.dumps(state, indent=1), encoding="utf-8")
    return folder


def fetch(rig: Rig, job: str, out: Path, wait_analysis: bool, *, write: Any = print) -> Path:
    """Download a job's files; with WAIT_ANALYSIS, once the full analysis of its videos is over."""
    shown = ""
    while True:
        state = rig.call("GET", f"/jobs/{job}")
        waiting = unfinished(state) if wait_analysis else []
        if not waiting:
            break
        entries = state["analysis"]
        line = "; ".join(f"{name} {entries[name]['state']} {entries[name]['progress']:g}%"
                         + (" (paused: a job runs)" if entries[name].get("paused") else "") for name in waiting)
        if line != shown:
            write(f"analysis: {line}")
            shown = line
        time.sleep(5)
    folder = download(rig, state, job_folder(out, job, state.get("name") or "job"))
    for name, entry in (state.get("analysis") or {}).items():
        done = f", {entry['droplets']} droplets in {entry['seconds']:g} s" if entry["state"] == "done" else ""
        write(f"analysis of {name}: {entry['state']}{done}" + (f": {entry['error']}" if entry.get("error") else ""))
    write(f"{len(state['files'])} files in {folder}")
    return folder
