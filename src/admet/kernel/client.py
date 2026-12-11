"""Submit jobs and receive their recordings and measurements into an ADMET home."""

from __future__ import annotations

import json
import os
import time
import tempfile
import shutil
import urllib.error
import urllib.request
from http.client import IncompleteRead
from zipfile import BadZipFile
from pathlib import Path
from typing import Any

ENV_URL, ENV_TOKEN = "ADMET_RIG_URL", "ADMET_RIG_TOKEN"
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

    def receive(self, job: str, out: Path, *, videos: bool = False) -> Path:
        """This job's delivery (its files, its runs' and their measurements; the videos too with VIDEOS)
        into the home OUT, waiting until the kernel has measured every recording."""
        from admet.kernel.delivery import receive
        request = urllib.request.Request(f"{self.url}/jobs/{job}/delivery" + ("?videos=1" if videos else ""),
                                         headers={"Authorization": f"Bearer {self.token}"})
        out.mkdir(parents=True, exist_ok=True)
        failures = 0
        while True:
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    if response.status == 202:
                        failures = 0
                        continue
                    with tempfile.TemporaryFile(dir=out) as archive:
                        shutil.copyfileobj(response, archive, length=1024 * 1024)
                        archive.seek(0)
                        return receive(archive, out, job)
            except urllib.error.HTTPError as exc:
                raise RigError(f"Delivery of {job} failed: HTTP {exc.code}") from exc
            except (urllib.error.URLError, ConnectionError, TimeoutError, IncompleteRead, BadZipFile) as exc:
                failures += 1
                if failures < 4:
                    time.sleep(failures)
                    continue
                raise RigError(f"Connection interrupted. Resume with admet exec fetch {job}") from exc
            except (OSError, ValueError) as exc:
                raise RigError(f"Delivery of {job} failed: {exc}. Retry with admet exec fetch {job} --wait-analysis") from exc


def follow(rig: Rig, job: str, out: Path, name: str, *, local: bool = False, wait: bool = False,
           videos: bool = False, write: Any = print) -> dict[str, Any]:
    """JOB's output as it comes, until it ends; its last state. The delivery (into the home OUT) follows
    at once when its recordings are measured, else with WAIT; otherwise ``admet exec fetch JOB`` later.
    LOCAL when the kernel runs in this process: Enter answers a waiting job here."""
    folder = out / "jobs" / job
    write(f"job {job}; delivery into {folder}")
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
    write(f"{state['state']}: result {json.dumps(state['result'])}")
    if state["error"]:
        write(state["error"])
    pending = unfinished(state)
    if pending and not wait:
        write(f"measurement pending for {', '.join(pending)}: " + (
            "a kernel serving this home measures it while idle" if local else
            f"the rig measures it while idle; later: admet exec fetch {job}"))
        return state
    if pending:
        write(f"waiting for the measurement of {', '.join(pending)}")
    folder = rig.receive(job, out, videos=videos)
    write(f"received job {job} in {folder}; runs: {', '.join(state['runs']) or 'none'}")
    state = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    for entry in state.get("analysis", {}).values():
        if entry["state"] == "failed":
            write(f"Analysis failed for {entry['video']}: {entry.get('error', '')}")
    return state


def unfinished(state: dict[str, Any]) -> list[str]:
    """The job's videos whose full analysis is still to come."""
    return [name for name, entry in (state.get("analysis") or {}).items() if entry["state"] in ("pending", "running")]


def fetch(rig: Rig, job: str, out: Path, *, videos: bool = False, write: Any = print) -> Path:
    """JOB's delivery into the home OUT once its recordings are measured (the videos too with VIDEOS)."""
    folder = rig.receive(job, out, videos=videos)
    write(f"received job {job} in {folder}")
    return folder
