"""admet agent: the rig run from another computer on the local network, one script at a time.

A job is a Python script sent over HTTP. It runs inside the agent with the rig's ADMET service in
hand (``service``), a folder of its own for what it writes (``out``), ``check()`` to stop early when
the job is cancelled, and ``RESULT`` for what it hands back. Its printed lines and log come back
with it. Every request carries the agent's token; every job is kept with its script.

The liquid budget is the agent's, not the script's: it counts what the flow sensors deliver on each
channel and, once a channel has given its share, zeroes every channel, stops the job and refuses
any job after it. The budget outlives the agent: it is kept in agent.db beside control.db, and an
agent started without --budget carries on from it; --budget is a refill and starts the count over. After each job every video the job recorded becomes a grid of 64 of its frames
and the video is removed (unless the agent keeps videos); everything else the run wrote stays.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger(__name__)

CHANNELS = {0: "oil", 1: "m1", 2: "m2"}          # sensor index -> its name in --budget
DEFAULT_BUDGET = {"oil": 4000.0, "m1": 700.0, "m2": 700.0}
OUTPUT_LINES = 2000                               # lines of a job's output kept
SAVE_EVERY_S = 1.0                                # the budget is written at most this often while liquid moves


class Cancelled(Exception):
    """The job was asked to stop."""


class BudgetStore:
    """The budget kept between agents: each channel's limit and what it has delivered, µL."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS budget (channel TEXT PRIMARY KEY, limit_ul REAL NOT NULL, "
                               "used_ul REAL NOT NULL, updated_at TEXT NOT NULL)")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    def load(self) -> tuple[dict[str, float], dict[str, float]] | None:
        with self._connect() as connection:
            rows = connection.execute("SELECT channel, limit_ul, used_ul FROM budget").fetchall()
        if not rows:
            return None
        return {c: float(limit) for c, limit, _ in rows}, {c: float(used) for c, _, used in rows}

    def save(self, limits: dict[str, float], used: dict[str, float]) -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.executemany("INSERT OR REPLACE INTO budget VALUES (?, ?, ?, ?)",
                                   [(name, limits[name], used.get(name, 0.0), stamp) for name in limits])


class Budget:
    """What each channel may still deliver, µL, counted from the sensors' volumes as they rise."""

    def __init__(self, limits: dict[str, float], used: dict[str, float] | None = None,
                 store: BudgetStore | None = None) -> None:
        self.limits = dict(limits)
        self.used = {name: float((used or {}).get(name, 0.0)) for name in limits}
        self._last: dict[int, float] = {}
        self._source: Any = None
        self.tripped = [name for name in self.limits if self.used[name] >= self.limits[name]]
        self.lock = threading.Lock()
        self.store = store
        self._saved_at = 0.0
        self._dirty = False
        if store is not None:
            store.save(self.limits, self.used)

    def save(self) -> None:
        """What has been counted, kept for the next agent."""
        with self.lock:
            limits, used, self._dirty = dict(self.limits), dict(self.used), False
        if self.store is not None:
            self.store.save(limits, used)
            self._saved_at = time.monotonic()

    def update(self, source: Any, volumes: dict[int, float]) -> list[str]:
        """Add what each sensor delivered since the last reading; the channels now over their share.
        A new SOURCE (a reconnect starts the counters over) is a new baseline, not a delivery."""
        with self.lock:
            if source is not self._source:
                self._source, self._last = source, dict(volumes)
                return list(self.tripped)
            for index, volume in volumes.items():
                name = CHANNELS.get(index)
                previous = self._last.get(index, volume)
                self._last[index] = volume
                if name in self.used and volume > previous:
                    self.used[name] += volume - previous
                    self._dirty = True
            over = [name for name in self.limits if self.used[name] >= self.limits[name]]
            newly = [name for name in over if name not in self.tripped]
            self.tripped.extend(newly)
            tripped, due = list(self.tripped), self._dirty and (newly or time.monotonic() - self._saved_at >= SAVE_EVERY_S)
        if due:
            self.save()
        return tripped

    def as_dict(self) -> dict[str, Any]:
        with self.lock:
            return {name: {"limit_ul": self.limits[name], "used_ul": round(self.used[name], 2),
                           "left_ul": round(max(0.0, self.limits[name] - self.used[name]), 2)} for name in self.limits} \
                | {"tripped": list(self.tripped)}


@dataclass
class Job:
    id: str
    name: str
    script: str
    folder: Path
    state: str = "queued"                         # queued, running, done, failed, cancelled
    output: list[str] = field(default_factory=list)
    result: Any = None
    error: str = ""
    submitted_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    started_at: str = ""
    ended_at: str = ""
    cancel: threading.Event = field(default_factory=threading.Event)
    thumbnails: list[str] = field(default_factory=list)

    def summary(self, *, lines: int = 200) -> dict[str, Any]:
        files = sorted(p.name for p in self.folder.iterdir() if p.is_file()) if self.folder.is_dir() else []
        return {"id": self.id, "name": self.name, "state": self.state, "submitted_at": self.submitted_at,
                "started_at": self.started_at, "ended_at": self.ended_at, "error": self.error,
                "result": self.result, "output": self.output[-lines:], "files": files, "thumbnails": self.thumbnails}


def say(text: str) -> None:
    """A line on the agent's own console, for whoever stands at the rig."""
    console = sys.__stdout__
    if console is not None:
        console.write(f"[{datetime.now():%H:%M:%S}] {text}\n")
        console.flush()


class _Lines(io.TextIOBase):
    """A stream that appends whole lines to a job's output, each echoed on the agent's console."""

    def __init__(self, job: Job) -> None:
        self.job, self._partial = job, ""

    def write(self, text: str) -> int:
        self._partial += text
        *done, self._partial = self._partial.split("\n")
        self.job.output.extend(done)
        del self.job.output[:-OUTPUT_LINES]
        for line in done:
            say(f"  {self.job.name} | {line}")
        return len(text)


class _LogLines(logging.Handler):
    def __init__(self, job: Job) -> None:
        super().__init__(logging.INFO)
        self.job = job
        self.setFormatter(logging.Formatter("[%(asctime)s %(name)s %(levelname)s] %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.job.output.append(self.format(record))
        del self.job.output[:-OUTPUT_LINES]


class Agent:
    def __init__(self, home: Any, token: str, budget: dict[str, float] | None = None, *, keep_videos: bool = False) -> None:
        from admet.core.service import Admet

        if not token or len(token) < 8:
            raise ValueError("the agent needs a token of 8 characters at least")
        self.home, self.token, self.keep_videos = home, token, keep_videos
        self.service = Admet(home=home.root)
        store = BudgetStore(Path(home.control_dir) / "agent.db")
        if budget is not None:
            self.budget = Budget(budget, store=store)                     # a refill: the count starts over
        else:
            limits, used = store.load() or (DEFAULT_BUDGET, None)
            self.budget = Budget(limits, used, store=store)
        self.jobs: dict[str, Job] = {}
        self.jobs_dir = Path(home.root) / "agent" / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._queue: list[Job] = []
        self._wake = threading.Condition()
        self._stop = threading.Event()
        self.current: Job | None = None

    # -- jobs ------------------------------------------------------------------------------------
    def submit(self, script: str, name: str = "") -> Job:
        if self.budget.tripped:
            raise RuntimeError(f"the liquid budget is spent on {', '.join(self.budget.tripped)}; restart the agent "
                               f"with a new --budget once the reservoirs are refilled")
        job_id = f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"
        job = Job(job_id, name or job_id, script, self.jobs_dir / job_id)
        job.folder.mkdir(parents=True)
        (job.folder / "script.py").write_text(script, encoding="utf-8")
        self.jobs[job_id] = job
        say(f"job {job.name} ({job_id}) received: {_headline(script)}")
        with self._wake:
            self._queue.append(job)
            self._wake.notify()
        return job

    def cancel(self, job_id: str) -> Job:
        job = self.jobs[job_id]
        job.cancel.set()
        if job.state == "queued":
            job.state = "cancelled"
        elif job.state == "running":
            self.estop("job cancelled")
        return job

    def estop(self, reason: str) -> dict[str, Any]:
        try:
            return self.service.emergency_stop(reason)
        except Exception as exc:
            log.exception("emergency stop failed")
            return {"error": str(exc)}

    def _run(self, job: Job) -> None:
        job.state, job.started_at = "running", datetime.now().isoformat(timespec="seconds")
        started = time.time()
        say(f"job {job.name} started")
        runs_before = self._run_folders()

        def check() -> None:
            if self.budget.tripped:
                raise Cancelled(f"liquid budget spent on {', '.join(self.budget.tripped)}")
            if job.cancel.is_set():
                raise Cancelled("cancelled")

        namespace = {"__name__": "__job__", "service": self.service, "out": job.folder, "check": check,
                     "budget": self.budget, "RESULT": None}
        handler = _LogLines(job)
        logging.getLogger("admet").addHandler(handler)
        try:
            with contextlib.redirect_stdout(_Lines(job)):
                exec(compile(job.script, f"{job.name}.py", "exec"), namespace)
            job.result, job.state = _plain(namespace.get("RESULT")), "done"
        except Cancelled as exc:
            job.state, job.error = "cancelled", str(exc)
        except BaseException as exc:                       # a script's SystemExit too: the agent stays up
            job.state, job.error = "failed", "".join(traceback.format_exception(exc))[-4000:]
            job.output.append(job.error)
        finally:
            logging.getLogger("admet").removeHandler(handler)
            job.ended_at = datetime.now().isoformat(timespec="seconds")
            try:
                job.thumbnails = self._settle_videos(runs_before, started)
            except Exception:
                log.exception("videos of job %s could not be settled", job.id)
            (job.folder / "job.json").write_text(json.dumps(job.summary(lines=OUTPUT_LINES), indent=1, default=str),
                                                 encoding="utf-8")
            used = ", ".join(f"{name} {spent['used_ul']:g}/{spent['limit_ul']:g} uL"
                             for name, spent in self.budget.as_dict().items() if name != "tripped")
            reason = f": {job.error.strip().splitlines()[-1]}" if job.error else ""
            say(f"job {job.name} {job.state} after {time.time() - started:.1f} s{reason}; liquid used {used}")

    def _run_folders(self) -> set[str]:
        runs = Path(self.home.data_dir) / "runs"
        return {p.name for p in runs.iterdir()} if runs.is_dir() else set()

    def _settle_videos(self, before: set[str], started: float) -> list[str]:
        """Each video the job's runs recorded becomes a grid of its frames; the video goes unless kept."""
        from admet.core.thumbnails import frame_grid
        from admet.engines.acquisition.camera.video import wait_for_writers

        wait_for_writers(120)
        runs = Path(self.home.data_dir) / "runs"
        made = []
        for folder in (runs.iterdir() if runs.is_dir() else []):
            if folder.name in before and folder.stat().st_mtime < started:
                continue
            for video in sorted(folder.glob("*.avi")):
                if video.stat().st_mtime < started:
                    continue
                try:
                    made.append(str(frame_grid(video).relative_to(self.home.data_dir)))
                except Exception as exc:
                    log.warning("no frame grid for %s: %s", video.name, exc)
                    continue
                if not self.keep_videos:
                    video.unlink(missing_ok=True)
        return made

    def worker(self) -> None:
        while not self._stop.is_set():
            with self._wake:
                while not self._queue and not self._stop.is_set():
                    self._wake.wait(0.5)
                if self._stop.is_set():
                    return
                job = self._queue.pop(0)
            if job.state == "cancelled":
                continue
            self.current = job
            self._run(job)
            self.current = None

    def watch_budget(self) -> None:
        """Read the sensors' volumes a few times a second; a channel over its share stops everything."""
        while not self._stop.is_set():
            try:
                engine = self.service.engine("acquisition")
                acquisition = getattr(engine, "_acquisition", None)
                if acquisition is not None and acquisition.is_alive():
                    volumes = {i: float(acquisition.get_volume(i)) for i in CHANNELS}
                    before = list(self.budget.tripped)
                    over = self.budget.update(acquisition, volumes)
                    if over and over != before:
                        log.error("liquid budget spent on %s: every channel zeroed", ", ".join(over))
                        self.estop(f"liquid budget spent on {', '.join(over)}")
                        if self.current is not None:
                            self.current.cancel.set()
            except Exception:
                log.debug("budget reading failed", exc_info=True)
            self._stop.wait(0.2)

    def status(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            state = self.service.state()
        return {"budget": self.budget.as_dict(), "current": self.current.id if self.current else None,
                "queued": [j.id for j in self._queue], "state": _plain(state),
                "jobs": [{"id": j.id, "name": j.name, "state": j.state} for j in list(self.jobs.values())[-20:]]}

    def stop(self) -> None:
        self._stop.set()
        self.budget.save()
        with self._wake:
            self._wake.notify_all()


def _headline(script: str) -> str:
    """The first line of a script's docstring, else its first line of code."""
    for line in script.splitlines():
        line = line.strip().strip('"').strip("'").strip()
        if line and not line.startswith(("#", "from ", "import ")):
            return line[:120]
    return ""


def _plain(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return str(value)


# -- HTTP ----------------------------------------------------------------------------------------
def handler_for(agent: Agent) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "admet-agent"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.info("%s %s", self.address_string(), fmt % args)

        def _send(self, code: int, payload: Any = None, *, raw: bytes | None = None, kind: str = "application/json") -> None:
            body = raw if raw is not None else json.dumps(payload, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self) -> bool:
            if self.headers.get("Authorization", "") == f"Bearer {agent.token}":
                return True
            self._send(401, {"error": "a token is needed: Authorization: Bearer <token>"})
            return False

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"{}") if length else {}

        def do_GET(self) -> None:
            if not self._authorised():
                return
            parts = [unquote(p) for p in urlparse(self.path).path.strip("/").split("/") if p]
            try:
                if parts == ["status"]:
                    return self._send(200, agent.status())
                if len(parts) == 2 and parts[0] == "jobs":
                    job = agent.jobs[parts[1]]
                    since = int(parse_qs(urlparse(self.path).query).get("since", ["0"])[0] or 0)
                    return self._send(200, {**job.summary(lines=OUTPUT_LINES), "output": job.output[since:],
                                            "output_count": len(job.output)})
                if len(parts) == 4 and parts[0] == "jobs" and parts[2] == "files":
                    return self._file(agent.jobs[parts[1]].folder, parts[3])
                if parts and parts[0] == "data":
                    return self._file(Path(agent.home.data_dir), "/".join(parts[1:]))
            except KeyError:
                return self._send(404, {"error": "no such job"})
            self._send(404, {"error": f"nothing at {self.path}"})

        def _file(self, root: Path, relative: str) -> None:
            path = (root / relative).resolve()
            if not path.is_relative_to(root.resolve()):
                return self._send(403, {"error": "outside the agent's folders"})
            if path.is_dir():
                return self._send(200, sorted(p.name + ("/" if p.is_dir() else "") for p in path.iterdir()))
            if not path.is_file():
                return self._send(404, {"error": f"no {relative}"})
            self._send(200, raw=path.read_bytes(), kind="application/octet-stream")

        def do_POST(self) -> None:
            if not self._authorised():
                return
            parts = [p for p in urlparse(self.path).path.strip("/").split("/") if p]
            try:
                if parts == ["jobs"]:
                    body = self._body()
                    job = agent.submit(str(body.get("script") or ""), str(body.get("name") or ""))
                    return self._send(201, {"id": job.id})
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
                    return self._send(200, agent.cancel(parts[1]).summary())
                if parts == ["estop"]:
                    for job in [agent.current] if agent.current else []:
                        job.cancel.set()
                    return self._send(200, _plain(agent.estop("emergency stop asked for over the network")))
            except KeyError:
                return self._send(404, {"error": "no such job"})
            except RuntimeError as exc:
                return self._send(409, {"error": str(exc)})
            self._send(404, {"error": f"nothing at {self.path}"})

    return Handler


def serve(agent: Agent, host: str = "0.0.0.0", port: int = 8765) -> ThreadingHTTPServer:
    """The agent's server, its worker and its budget watch started; the server, for shutting down."""
    server = ThreadingHTTPServer((host, port), handler_for(agent))
    for target, name in ((agent.worker, "AgentWorker"), (agent.watch_budget, "AgentBudget"),
                         (server.serve_forever, "AgentHTTP")):
        threading.Thread(target=target, name=name, daemon=True).start()
    return server


def parse_budget(text: str) -> dict[str, float] | None:
    """oil=4000,m1=700,m2=700 as limits, µL; a name left out keeps its default. None for no text:
    the agent then carries on from the budget it kept."""
    if not str(text or "").strip():
        return None
    limits = dict(DEFAULT_BUDGET)
    for part in filter(None, (p.strip() for p in str(text or "").split(","))):
        name, _, value = part.partition("=")
        if name.strip() not in limits:
            raise ValueError(f"--budget names oil, m1 and m2, not {name.strip()!r}")
        limits[name.strip()] = float(value)
    return limits
