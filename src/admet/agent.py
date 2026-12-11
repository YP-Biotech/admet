"""The kernel behind admet serve: the rig run from another computer on the local network, one job at a time.

A job is a Python script sent over HTTP, or a registered command with its arguments (admet.kernel.commands)
which becomes the one-line script ``RESULT = command("stepped", ...)``. It runs inside the agent with the
rig's ADMET service in hand (``service``), a folder of its own for what it writes (``out``), ``check()``
to stop early when the job is cancelled, and ``RESULT`` for what it hands back; ``rig`` holds the built-in
commands (admet.rig_commands) and ``wait_for_user(message)`` waits for the person at the rig to press Enter
in the agent's console or for ``POST /jobs/<id>/continue``. Its printed lines and the warnings of
its log come back with it; the agent's whole log, each request included, goes to logs/agent.log in
the home. Every request carries the agent's token; every job is kept with its script in jobs/<id>/
and indexed in the home's admet.db, so the jobs are listed after a restart too. A line typed
in the agent's console while no job waits is a command (``help`` lists them from the registry): the
rig's commands, sent as ordinary jobs, and status, cancel and estop, so the rig works without the
network too. A command that needs the rig is refused on an analysis-only kernel.

A job owns its keyword run from dispatch. Acquisition keeps videos, sensor data and the QC report
in runs/<word>. Idle time measures each recording into analyze/results. The sender receives the
job, its runs and analysis over the authenticated delivery endpoint. The liquid counters are
telemetry. The generation guards pause at rest until acknowledged.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import logging
import logging.handlers
import queue
import shlex
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger(__name__)

CHANNELS = {0: "oil", 1: "m1", 2: "m2"}          # sensor index -> its name in the budget
DEFAULT_BUDGET = {"oil": 4000.0, "m1": 700.0, "m2": 700.0}
OUTPUT_LINES = 2000                               # lines of a job's output kept
CONSOLE_LINES = 1000                              # lines waiting for the console before more are dropped
STD_INPUT_HANDLE = -10
ENABLE_QUICK_EDIT_MODE = 0x40
ENABLE_EXTENDED_FLAGS = 0x80
ENCODE_WAIT_S = 600.0                             # the least time a run's recordings get to finish encoding
ENCODE_BYTES_PER_S = 10e6                         # a slow encode, for the wait a large recording gets
LOG_BYTES, LOG_FILES = 5_000_000, 5                # agent.log rotated at this size, this many kept
ALWAYS_TYPED = ("help", "status", "cancel", "estop", "continue")   # console commands that work while a job waits
ANALYSIS_SAY_S = 5.0                              # the least time between two progress lines of an analysis
ANALYSIS_YIELD_S = 30.0                           # the longest a starting job waits for the analysis to pause
ANALYSIS_STOP_S = 10.0                            # the longest a stopping agent waits for the analysis to leave
NOT_FETCHED = (".avi", ".raw", ".video.json")     # a run folder's files a client never fetches, with run.db


class Cancelled(Exception):
    """The job was asked to stop."""


class AnalysisStopped(BaseException):
    """The agent is stopping: the analysis under way is left for its next start (no Exception, so
    nothing in the pipeline takes it for a failure)."""


class Budget:
    """What each channel may still deliver, µL, counted from the sensors' volumes as they rise.
    SOURCE says where the limits came from: "default", "session 4" (its setup), "given"."""

    def __init__(self, limits: dict[str, float], source: str = "default") -> None:
        self.limits = dict(limits)
        self.source = source
        self.used = {name: 0.0 for name in limits}
        self._last: dict[int, float] = {}
        self._source: Any = None
        self.tripped: list[str] = []
        self.on_hold = False
        self.lock = threading.Lock()

    def reset(self, limits: dict[str, float], source: str) -> None:
        """New LIMITS from SOURCE, the counters started over; what the sensors read so far stays the baseline."""
        with self.lock:
            self.limits, self.source = dict(limits), source
            self.used = {name: 0.0 for name in self.limits}
            self.tripped = []

    @contextlib.contextmanager
    def paused(self) -> Any:
        """Nothing counted while inside (a wash's IPA and air are not the reservoirs' liquid);
        as it was afterwards."""
        with self.lock:
            before, self.on_hold = self.on_hold, True
        try:
            yield self
        finally:
            with self.lock:
                self.on_hold = before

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
                if name in self.used and volume > previous and not self.on_hold:
                    self.used[name] += volume - previous
            return list(self.tripped)

    def as_dict(self) -> dict[str, Any]:
        with self.lock:
            return {name: {"limit_ul": self.limits[name], "used_ul": round(self.used[name], 2),
                           "left_ul": round(max(0.0, self.limits[name] - self.used[name]), 2)} for name in self.limits} \
                | {"tripped": list(self.tripped), "source": self.source}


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
    generating: threading.Event = field(default_factory=threading.Event)
    thumbnails: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    waiting: str = ""                             # what the job waits for the person at the rig to do
    proceed: threading.Event = field(default_factory=threading.Event)
    answer: str = ""                              # the line typed with the Enter that let the job go on
    runs: list[str] = field(default_factory=list)                     # the run it opened (one at most)
    analysis: dict[str, dict[str, Any]] = field(default_factory=dict)  # each video's full analysis, by run
    keep_video: bool = False                      # its recordings keep their video after the full analysis
    runs_dir: Path | None = None                  # where the runs are, for the run's files among the job's

    def files(self) -> list[str]:
        """The job's own files, then its runs' (prefixed with the run's word when it has several):
        the reports and analyses, never the videos nor run.db."""
        found = sorted(p.name for p in self.folder.iterdir() if p.is_file() and not p.name.startswith(".")) if self.folder.is_dir() else []
        for word in self.runs:
            folder = self._run_folder(word)
            if folder is not None:
                found += [f"{self._prefix(word)}{name}" for name in run_files(folder)]
        found.extend(self.report_files())
        return sorted(set(found))

    def report_files(self) -> dict[str, Path]:
        found = {}
        for entry in list(self.analysis.values()):
            if entry.get("report_path") and entry["run"] in self.runs:
                folder = self.folder.parent.parent / "analyze" / "reports" / entry["run"] / Path(entry["video"]).stem
                for name in run_files(folder):
                    found[self._prefix(entry["run"]) + name] = folder / name
        return found

    def file(self, name: str) -> Path | None:
        """The file NAME of files() on disk; None when the job has none so named."""
        if "/" in name or "\\" in name or name in (".", "..") or not name:
            return None
        if (self.folder / name).is_file():
            return self.folder / name
        for word in self.runs:
            prefix, folder = self._prefix(word), self._run_folder(word)
            if folder is not None and name.startswith(prefix) and name[len(prefix):] in run_files(folder):
                return folder / name[len(prefix):]
        return self.report_files().get(name)

    def _prefix(self, word: str) -> str:
        return "" if len(self.runs) == 1 else f"{word}."

    def _run_folder(self, word: str) -> Path | None:
        return self.runs_dir / word if self.runs_dir is not None else None

    def summary(self, *, lines: int = 200) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "state": self.state, "waiting": self.waiting,
                "submitted_at": self.submitted_at,
                "started_at": self.started_at, "ended_at": self.ended_at, "error": self.error,
                "result": self.result, "output": self.output[-lines:], "files": self.files(),
                "thumbnails": self.thumbnails,
                "warnings": self.warnings, "runs": self.runs, "keep_video": self.keep_video,
                "analysis": {key: dict(entry) for key, entry in list(self.analysis.items())}}

    def indexed(self) -> dict[str, Any]:
        """The job's row of the home's jobs index."""
        return {"id": self.id, "name": self.name, "state": self.state, "runs": list(self.runs),
                "submitted_at": self.submitted_at, "started_at": self.started_at, "ended_at": self.ended_at}

    @classmethod
    def saved(cls, folder: Path, row: dict[str, Any] | None = None) -> Job:
        """The job kept in FOLDER by an earlier agent: its job.json, and ROW, its row of the jobs index,
        which says what it was when the kernel last wrote it."""
        try:
            data = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = {**data, **(row or {})}
        script = folder / "script.py"
        return cls(str(data.get("id") or folder.name), str(data.get("name") or folder.name),
                   script.read_text(encoding="utf-8") if script.is_file() else "", folder,
                   state=str(data.get("state") or "done"), output=list(data.get("output") or []),
                   result=data.get("result"), error=str(data.get("error") or ""),
                   submitted_at=str(data.get("submitted_at") or ""), started_at=str(data.get("started_at") or ""),
                   ended_at=str(data.get("ended_at") or ""), thumbnails=list(data.get("thumbnails") or []),
                   warnings=list(data.get("warnings") or []), runs=list(data.get("runs") or []),
                   analysis=dict(data.get("analysis") or {}), keep_video=bool(data.get("keep_video")),
                   runs_dir=folder.parent.parent / "runs")

    def save(self) -> None:
        from admet.core.files import write_atomic
        write_atomic(self.folder / "job.json", json.dumps(self.summary(lines=OUTPUT_LINES), indent=1, default=str))

    def warn(self, text: str) -> None:
        """A warning kept with the job, in its output and on the agent's console."""
        self.warnings.append(text)
        self.output.append(f"warning: {text}")
        say(f"  {self.name} | warning: {text}")


def run_files(folder: Path) -> list[str]:
    """A run folder's files a client fetches: its reports and analyses, not its videos nor its record."""
    if not folder.is_dir():
        return []
    return sorted(p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")
                  and not p.name.endswith(NOT_FETCHED) and not p.name.startswith("run.db"))


@dataclass
class Analysis:
    """A recorded video waiting for, or under, its full analysis."""
    run: str
    folder: Path                                   # the run's
    video: Path
    stem: str                                      # before each output's name in the run's folder
    job: Job | None                                # the job that recorded it, when known
    keep_video: bool = False
    entry: dict[str, Any] = field(default_factory=dict)
    paused_s: float = 0.0

    @property
    def name(self) -> str:
        return f"{self.run}/{self.video.name}"

    @property
    def kept(self) -> Path:
        """Where the chunks measured so far are kept."""
        return self.folder / ".analysis" / self.video.stem


class Console:
    """Lines for the agent's console, written by a thread of their own: a console that stops taking
    them (a selection in a Windows console pauses it) never stops a job. While the console is stuck
    and the queue is full, lines are dropped, and how many is said once it takes lines again."""

    def __init__(self, stream: Any = None, size: int = CONSOLE_LINES) -> None:
        self._stream = stream
        self._lines: queue.Queue[str] = queue.Queue(size)
        self._dropped = 0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def put(self, line: str) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._write, name="AgentConsole", daemon=True)
                self._thread.start()
        try:
            self._lines.put_nowait(line)
        except queue.Full:
            with self._lock:
                self._dropped += 1

    def _write(self) -> None:
        while True:
            line = self._lines.get()
            self._print(line)
            if self._lines.empty():
                with self._lock:
                    dropped, self._dropped = self._dropped, 0
                if dropped:
                    self._print(f"[{datetime.now():%H:%M:%S}] ({dropped} console lines dropped while the console "
                                f"was paused; the jobs' output keeps them)\n")

    def _print(self, text: str) -> None:
        console = self._stream if self._stream is not None else sys.__stdout__
        if console is None:
            return
        try:
            console.write(text)
            console.flush()
        except Exception:
            pass


_CONSOLE = Console()


def say(text: str) -> None:
    """A line on the agent's own console, for whoever stands at the rig; it never waits for the console."""
    _CONSOLE.put(f"[{datetime.now():%H:%M:%S}] {text}\n")


def console_to(console: Console) -> Console:
    """CONSOLE takes the agent's lines from now on (a one shot shows the job's output itself); the one before."""
    global _CONSOLE
    before, _CONSOLE = _CONSOLE, console
    return before


def quick_edit_off() -> bool:
    """QuickEdit switched off in the agent's Windows console, so a click in it selects nothing and
    never pauses the agent; whether it was. Nothing elsewhere, or without a console."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL
        handle = kernel32.GetStdHandle(STD_INPUT_HANDLE & 0xFFFFFFFF)
        if not handle or handle == ctypes.c_void_p(-1).value:
            return False
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS))
    except (AttributeError, OSError, ValueError):
        return False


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


class _JobStdout:
    """sys.stdout while a job runs: what the job's threads print goes to the job's output; the main
    thread (a one-shot client following the job from this process, a GUI front) keeps the stdout
    there was."""

    def __init__(self, original: Any, lines: _Lines) -> None:
        self.original, self.lines = original, lines

    def write(self, text: str) -> int:
        if threading.current_thread() is threading.main_thread():
            return self.original.write(text) if self.original is not None else 0
        return self.lines.write(text)

    def flush(self) -> None:
        if self.original is not None:
            self.original.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.original, name)


class _LogLines(logging.Handler):
    def __init__(self, job: Job) -> None:
        super().__init__(logging.WARNING)
        self.job = job
        self.setFormatter(logging.Formatter("[%(asctime)s %(name)s %(levelname)s] %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.job.output.append(self.format(record))
        del self.job.output[:-OUTPUT_LINES]


CONSOLE_HEADER = "commands typed here, each run with Enter (a job waiting for you takes Enter or its answer first):"


class ConsoleError(Exception):
    """A typed line the console does not run, with what to say instead."""


class _ConsoleParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise ConsoleError(f"{self.prog.split(' ', 1)[-1]}: {message}; type help for commands")

    def exit(self, status: int = 0, message: str | None = None) -> Any:
        raise ConsoleError(message or "")

    def print_help(self, file: Any = None) -> None:
        raise ConsoleError(self.format_help())


def console_parser() -> argparse.ArgumentParser:
    """The commands typed in the agent's console: every registered command, as the CLI parses it, and help."""
    from admet.kernel import commands

    parser = _ConsoleParser(prog="agent", add_help=False)
    sub = parser.add_subparsers(dest="command", required=True)
    commands.add_parsers(sub)
    sub.add_parser("help")
    return parser


class _ConsoleWarnings(logging.Handler):
    """Warnings and errors of the admet logs on the agent's console."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        say(f"{record.levelname.lower()}: {record.getMessage()}")


def log_to_file(root: Any) -> Path:
    """The admet logs from DEBUG up in ROOT/logs/agent.log, rotated, and their warnings on the agent's
    console; nothing else of them reaches stdout or stderr. The log file."""
    path = Path(root) / "logs" / "agent.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    file = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_BYTES, backupCount=LOG_FILES, encoding="utf-8")
    file.setLevel(logging.DEBUG)
    file.setFormatter(logging.Formatter("%(asctime)s %(threadName)s %(name)s %(levelname)s %(message)s"))
    logger = logging.getLogger("admet")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(file)
    logger.addHandler(_ConsoleWarnings())
    return path


def temp_home() -> Path:
    """A fresh temporary folder for the agent's home (admet agent --temp), removed by remove_temp_home."""
    return Path(tempfile.mkdtemp(prefix="admet-temp-"))


def remove_temp_home(root: Any) -> None:
    """ROOT and everything in it gone, the log files written there closed first (Windows deletes no
    open file); what cannot be removed is left."""
    root = Path(root).resolve()
    logger = logging.getLogger("admet")
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).resolve().is_relative_to(root):
            logger.removeHandler(handler)
            handler.close()
    shutil.rmtree(root, ignore_errors=True)


def seed_simulated_rig(home: Any) -> None:
    """Rig settings for the simulated camera in a fresh home: the 320×80 region at (0, 0) and the scale
    its walls give a 125 µm channel, so the camera steps work without a session setup first."""
    from admet.engines.acquisition.camera.simulated import WALLS

    width_um = 125.0
    home.update_rig(camera={"camera_width": 320, "camera_height": 80, "camera_offset_x": 0, "camera_offset_y": 0},
                    optics={"channel_width_um": width_um, "frame": [320, 80], "method": "simulated",
                            "microns_per_pixel": round(width_um / (WALLS[1] - WALLS[0]), 4), "wall_px": list(WALLS)})


class _Progress:
    """An analysis's progress kept in its entry, and said on the console every 10 %, ANALYSIS_SAY_S
    apart at least, with the time it took so far (pauses left out) and a guess of the time left."""

    def __init__(self, item: Analysis, started: float) -> None:
        self.item, self.started = item, started
        self.first: float | None = None                 # the percent it started at, kept chunks counted
        self.said, self.said_at = 0, started

    def __call__(self, percent: float, chunk: int | None = None, chunks: int | None = None) -> None:
        percent = float(percent)
        self.item.entry["progress"] = round(percent, 1)
        if self.first is None:
            self.first, self.said = percent, int(percent // 10) * 10
        step = int(percent // 10) * 10
        now = time.monotonic()
        if step <= self.said or step >= 100 or now - self.said_at < ANALYSIS_SAY_S:
            return
        self.said, self.said_at = step, now
        elapsed = now - self.started - self.item.paused_s
        left = elapsed * (100 - percent) / (percent - self.first) if percent > self.first else 0.0
        where = f"chunk {chunk} of {chunks}, " if chunk and chunks else ""
        say(f"analysis of {self.item.name} {step} % ({where}{_clock(elapsed)} elapsed, ~{_clock(left)} left)")


def _clock(seconds: float) -> str:
    minutes, second = divmod(int(max(seconds, 0.0)), 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours}:{minute:02d}:{second:02d}" if hours else f"{minute}:{second:02d}"


class Agent:
    """The kernel on HOME. RIG says whether it serves a rig (instruments found, or simulated), None when
    not probed; a command that needs the rig is refused only when RIG is False. BUDGET given wins over
    the latest session's and the default."""

    def __init__(self, home: Any, token: str, budget: dict[str, float] | None = None, *, keep_videos: bool = False,
                 simulated: bool = False, rig: bool | None = None) -> None:
        from admet.core.service import Admet

        if not token or len(token) < 8:
            raise ValueError("the agent needs a token of 8 characters at least")
        self.home, self.token, self.keep_videos, self.simulated = home, token, keep_videos, simulated
        self.rig = True if simulated else rig
        self.encode_wait = ENCODE_WAIT_S
        self.service = Admet(home=home.root)
        if simulated:
            from admet.engines.acquisition.camera.camera import Camera
            from admet.engines.acquisition.camera.simulated import simulated_pylon

            self.service.engine("acquisition").camera = Camera(pylon_module=simulated_pylon())
        self.budget = Budget(budget, "given") if budget else self._session_budget()
        from admet.kernel.jobs import JobStore

        self.jobs: dict[str, Job] = {}
        self.jobs_dir = Path(home.jobs_dir)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_store = JobStore(home.database)
        from admet.kernel.live import LiveRun
        self.live = LiveRun()
        self._load_jobs()
        self._queue: list[Job] = []
        self._wake = threading.Condition()
        self._stop = threading.Event()
        self.current: Job | None = None
        from admet.kernel.measure import measure_recording

        self.analyse = measure_recording                  # (video, fps, optics, wait, progress, keep=) -> its tracks and scale
        self._analyses: list[Analysis] = []
        self._gate = threading.Condition()            # a job running and the analysis under way, kept apart
        self._job_active = False
        self._working = False                         # the analysis thread is measuring, not held
        self.analysing: Analysis | None = None
        self._recover_analyses()

    def _load_jobs(self) -> None:
        """The jobs an earlier kernel indexed, as they were when it last wrote them; one it left queued
        or running ended with it, so it is cancelled with the reason."""
        for row in self.jobs_store.list():
            job = Job.saved(self.jobs_dir / row["id"], row)
            if job.state in ("queued", "running"):
                job.state, job.error = "cancelled", f"the kernel stopped while the job was {row['state']}"
                job.ended_at = job.ended_at or datetime.now().isoformat(timespec="seconds")
                for word in job.runs:
                    if not self.service.runs.exists(word):
                        continue
                    run = self.service.runs.open(word)
                    if run.read().get("job") == job.id:
                        run.update(state="cancelled", job_state="cancelled", job_ended_at=job.ended_at)
                self.jobs_store.save(job.indexed())
                with contextlib.suppress(OSError):
                    job.save()
            self.jobs[job.id] = job

    def _session_budget(self) -> Budget:
        """The budget the latest session's setup left (details.budget), else the default."""
        from admet.core.sessions import SessionStore

        with contextlib.suppress(Exception):
            latest = SessionStore.of(self.service).latest()
            saved = ((latest or {}).get("details") or {}).get("budget")
            if latest and saved and len(saved) == len(CHANNELS):
                return Budget(dict(zip(CHANNELS.values(), (float(v) for v in saved))), f"session {latest['id']}")
        return Budget(DEFAULT_BUDGET, "default")

    def can_run(self, found: Any) -> bool:
        """Whether the registered command FOUND runs on this kernel: a rig's command needs the rig."""
        return not found.needs or self.rig is not False

    # -- jobs ------------------------------------------------------------------------------------
    def submit(self, script: str, name: str = "", *, keep_video: bool = False, return_to=None) -> Job:
        from admet.kernel.delivery import return_address
        from admet.core.files import write_atomic
        destination = return_address(return_to) if return_to is not None else None
        job_id = f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"
        job = Job(job_id, name or job_id, script, self.jobs_dir / job_id, keep_video=keep_video,
                  runs_dir=Path(self.home.runs_dir))
        job.folder.mkdir(parents=True)
        (job.folder / "script.py").write_text(script, encoding="utf-8")
        job.save()
        self.jobs[job_id] = job
        self.jobs_store.save(job.indexed())
        say(f"job {job.name} ({job_id}) received: {_headline(script)}")
        if destination:
            write_atomic(self.home.root / ".outbox" / f"{job_id}.json", json.dumps(destination))
        with self._wake:
            self._queue.append(job)
            self._wake.notify()
        return job

    def submit_command(self, name: str, args: dict[str, Any], job_name: str = "", *, return_to=None) -> Job:
        """The registered job command NAME with ARGS (as JSON gives them, or Python values) as a job;
        ValueError for arguments the command does not take, RuntimeError when this kernel cannot run it."""
        from admet.kernel import commands

        found = commands.get(name)
        if not found.job:
            raise ValueError(f"{name} is not a job: it runs at once")
        if not self.can_run(found):
            raise RuntimeError(f"{name} needs the {found.needs}: this kernel is analysis only (no instruments); "
                               "start admet serve at the rig, or with --simulated")
        valid = found.validate(args)
        return self.submit(found.job_script(valid), job_name or name, keep_video=bool(valid.get("keep_video")),
                           return_to=return_to)

    def run_service(self, name: str, args: dict[str, Any]) -> list[str]:
        """The registered service command NAME run now with ARGS; its result as lines for the console."""
        from admet.kernel import commands

        found = commands.get(name)
        if found.job:
            raise ValueError(f"{name} runs as a job")
        result = found(self, **args)
        return found.show(result) if found.show is not None else [json.dumps(_plain(result))]

    def help_lines(self) -> list[str]:
        from admet.kernel import commands

        return [CONSOLE_HEADER, *commands.help_lines(self.can_run)]

    def cancel(self, job_id: str) -> Job:
        """A queued job is dropped; a running one is told to stop and ends the way its command ends,
        the chip at the session's rest. Only ``estop`` drops every channel to zero."""
        job = self.jobs[job_id]
        job.cancel.set()
        if job.state == "queued":
            job.state = "cancelled"
            job.ended_at = datetime.now().isoformat(timespec="seconds")
            job.save()
            self.jobs_store.save(job.indexed())
            with self._gate:
                self._gate.notify_all()
        return job

    def proceed(self, job_id: str, text: str = "") -> Job:
        """The person at the rig has done what the job waits for, with TEXT as what they typed."""
        job = self.jobs[job_id]
        if not job.waiting:
            raise RuntimeError(f"job {job.name} is not waiting")
        job.answer = text
        job.proceed.set()
        return job

    def read_console(self, readline: Any) -> None:
        """Each line READLINE gives (Enter in the agent's console): the answer of the job waiting for
        the person at the rig, else a command (``help`` lists them)."""
        parser = console_parser()
        for line in iter(readline, ""):
            try:
                self.typed(line, parser)
            except Exception as exc:
                log.debug("the console line %r failed", line, exc_info=True)
                say(f"{exc}; type help for commands")

    def typed(self, line: str, parser: argparse.ArgumentParser | None = None) -> None:
        """A line typed in the agent's console: the waiting job's answer, or a command run (a job
        command submitted as ``console-<name>``, a service command run now and its lines said)."""
        from admet.kernel import commands

        text = line.strip()
        first = text.split()[0] if text else ""
        names = set(commands.COMMANDS) | {"help"}
        job = self.current
        if job is not None and job.waiting and first not in names:
            job.answer = text
            job.proceed.set()
            return
        if not text:
            return
        if first not in names:
            say(f"no command {first!r}; type help for commands")
            return
        if job is not None and job.waiting and first not in ALWAYS_TYPED:
            say(f"{job.name} waits for you: press Enter (or type its answer) first; "
                f"{', '.join(ALWAYS_TYPED)} work meanwhile")
            return
        try:
            args = (parser or console_parser()).parse_args(shlex.split(text))
        except ConsoleError as exc:
            for row in str(exc).rstrip().splitlines():
                say(row)
            return
        if args.command == "help":
            for row in self.help_lines():
                say(row)
            return
        found = commands.get(args.command)
        try:
            if found.job:
                self.submit_command(found.name, found.given(args), f"console-{found.name}")
            else:
                for row in self.run_service(found.name, found.given(args)):
                    say(row)
        except (ValueError, RuntimeError) as exc:
            say(f"{found.name}: {exc}")

    def estop(self, reason: str) -> dict[str, Any]:
        try:
            return self.service.emergency_stop(reason)
        except Exception as exc:
            log.exception("emergency stop failed")
            return {"error": str(exc)}

    def _run(self, job: Job) -> None:
        job.state, job.started_at = "running", datetime.now().isoformat(timespec="seconds")
        self.jobs_store.save(job.indexed())
        started = time.time()
        say(f"job {job.name} started")

        def check() -> None:
            if job.cancel.is_set():
                raise Cancelled("cancelled")

        def wait_for_user(message: str, timeout_s: float | None = None, *, answer: bool = False) -> Any:
            """Wait for the person at the rig: Enter in the agent's console or `admet exec continue`.
            Whether they answered before TIMEOUT_S; with ANSWER, the line they typed (None when not)."""
            job.proceed.clear()
            job.answer = ""
            job.waiting = message
            say("=" * 72)
            say(f">>> {job.name} waits: {message}")
            say(f">>> type the answer and press Enter here, or from another computer: "
                f"admet exec continue {job.id} 'ANSWER'" if answer
                else f">>> press Enter here, or from another computer: admet exec continue {job.id}")
            say("=" * 72)
            print(f"waiting: {message}")
            end = time.monotonic() + timeout_s if timeout_s is not None else None
            try:
                while not job.proceed.wait(0.2):
                    check()
                    if end is not None and time.monotonic() >= end:
                        return None if answer else False
                print(f"continued: {job.answer!r}" if answer else "continued")
                return job.answer if answer else True
            finally:
                job.waiting = ""

        from admet import rig_commands
        from admet.kernel import commands

        context = rig_commands.Context(self.service, job.folder, check, self.budget, wait_for_user, self.simulated,
                                       keep_video=job.keep_video, generating=job.generating)
        namespace = commands.namespace(context)
        handler = _LogLines(job)
        logging.getLogger("admet").addHandler(handler)
        original, proxy = sys.stdout, _JobStdout(sys.stdout, _Lines(job))
        sys.stdout = proxy
        state = "failed"                                   # the job ends once its recordings are settled
        try:
            def link_run(word):
                job.runs.append(word)
                self.jobs_store.save(job.indexed())
                job.save()

            self.service.begin_job(job.id, job.name, on_run=link_run)
            exec(compile(job.script, f"{job.name}.py", "exec"), namespace)
            self.service.wait_for_job_plans(check)
            job.result, state = _plain(namespace.get("RESULT")), "done"
        except rig_commands.GenerationPaused as exc:
            state, job.result = "done", {"outcome": "paused_at_rest", "reason": str(exc)}
        except Cancelled as exc:
            state, job.error = "cancelled", str(exc)
        except BaseException as exc:                       # a script's SystemExit too: the agent stays up
            job.error = "".join(traceback.format_exception(exc))[-4000:]
            job.output.append(job.error)
        finally:
            if sys.stdout is proxy:
                sys.stdout = original
            logging.getLogger("admet").removeHandler(handler)
            job.ended_at = datetime.now().isoformat(timespec="seconds")
            job.keep_video = job.keep_video or context.keep_video
            job.runs = self.service.end_job() or job.runs
            try:
                job.thumbnails = self._settle_videos(job, state)
            except Exception as exc:
                log.exception("videos of job %s could not be settled", job.id)
                job.warn(f"the recorded runs could not be settled: {exc}")
            job.state = state
            job.save()
            self.jobs_store.save(job.indexed())
            with self._gate:
                self._gate.notify_all()
            used = ", ".join(f"{name} {spent['used_ul']:g}/{spent['limit_ul']:g} uL"
                             for name, spent in self.budget.as_dict().items() if isinstance(spent, dict))
            reason = f": {job.error.strip().splitlines()[-1]}" if job.error else ""
            say(f"job {job.name} {job.state} after {time.time() - started:.1f} s{reason}; liquid used {used}")

    def _settle_videos(self, job: Job, state: str) -> list[str]:
        """The run the job opened gets its review files in its folder: each video's grid of frames
        (the video gone unless kept), data.csv and report.png, and the job's end in its record. The
        grids' names among the job's files."""
        from admet.core.full_analysis import read_rows
        from admet.core.run_report import draw_run_report
        from admet.core.rundb import timeline_rows
        from admet.core.thumbnails import frame_grid
        from admet.engines.acquisition.camera.tags import read_recording_tag
        from admet.engines.acquisition.camera.video import wait_for_writers

        if not job.runs:
            return []
        wait_for_writers(120)
        made = []
        for word in job.runs:
            folder = Path(self.home.runs_dir) / word
            prefix = "" if len(job.runs) == 1 else f"{word}."
            unfinished = self._wait_for_encodes(folder)
            for name, why in unfinished.items():
                job.analysis[f"{word}/{name}"] = {"run": word, "video": name, "state": "failed",
                                                   "progress": 0, "error": why}
                job.warn(f"no frame grid for {word}/{name}: {why}; what it recorded is kept")
            videos = [video for video in sorted(folder.glob("*.avi")) if not video.name.endswith(".part.avi")]
            spans = [_video_span(video, read_recording_tag(video)) for video in videos]
            framed = []
            try:
                timeline = self._timeline_of(folder)
                rows = timeline_rows(timeline)
                if rows:
                    _write_data(timeline, rows, [span for span in spans if span], folder / "data.csv")
                    draw_run_report(rows, folder / "report.png", title=word)
                    framed = read_rows(folder / "data.csv")
            except Exception as exc:
                log.warning("no data.csv or report.png for run %s: %s", word, exc)
            for video, span in zip(videos, spans):
                if video.name in unfinished:
                    continue
                qc = [row for row in framed if row.get("kind") == "qc" and row.get("video") == video.name]
                try:
                    grid = frame_grid(video, folder / "grid.png" if len(videos) == 1 else None,
                                      qc_rows=qc, fps=span[2] if span else 0.0)
                except Exception as exc:
                    job.warn(f"no frame grid for {word}/{video.name}: {exc}")
                else:
                    made.append(f"{prefix}{grid.name}")
                self._queue_analysis(Analysis(word, folder, video, "" if len(videos) == 1 else f"{video.stem}.",
                                              job, self.keep_videos or job.keep_video))
            with contextlib.suppress(Exception):
                outcome = job.result.get("outcome") if isinstance(job.result, dict) else None
                run_state = "completed" if state == "done" else state
                if outcome == "paused_at_rest":
                    run_state = outcome
                self.service.runs.open(word).update(state=run_state, outcome=outcome,
                                                    job_state=state, job_ended_at=job.ended_at)
        return made

    def _wait_for_encodes(self, folder: Path) -> dict[str, str]:
        """Wait while a recording in FOLDER is still being written or encoded (its .video.json goes once
        its video is whole), as long as its size needs and encode_wait at least; the videos not whole
        by then, with why."""
        needed = sum(_raw_bytes(info) for info in _encodes(folder).values()) / ENCODE_BYTES_PER_S
        deadline = time.monotonic() + max(self.encode_wait, needed)
        while True:
            infos = _encodes(folder)
            waiting = {name for name, info in infos.items() if info.get("status") not in ("failed", "done")}
            if not waiting or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        return {name: f"still {info.get('status') or 'encoding'} after the wait" if name in waiting
                else f"its encode failed: {info.get('reason') or 'no reason given'}"
                for name, info in infos.items()}

    def _timeline_of(self, folder: Path) -> Any:
        """Where a run's timeline is: its run.db once sealed, else its place in admet.db."""
        sealed = folder / "run.db"
        return sealed if sealed.is_file() else self.service.runs.open(folder.name).ref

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
            with self._gate:
                self._job_active = True
                if not self._gate.wait_for(lambda: not self._working, timeout=ANALYSIS_YIELD_S):
                    log.warning("the analysis did not pause within %g s; job %s starts anyway", ANALYSIS_YIELD_S, job.id)
            try:
                self._run(job)
            finally:
                self.current = None
                with self._gate:
                    self._job_active = False
                    self._gate.notify_all()

    # -- full analysis -----------------------------------------------------------------------------
    def _queue_analysis(self, item: Analysis) -> None:
        item.entry = {"run": item.run, "video": item.video.name, "state": "pending", "progress": 0.0, "paused": False,
                      "droplets": None, "seconds": None, "error": ""}     # every key now: read while it changes
        if item.job is not None:
            item.job.analysis[item.run if not item.stem else f"{item.run}/{item.video.name}"] = item.entry
        with self._gate:
            self._analyses.append(item)
            self._gate.notify_all()

    def analyser(self) -> None:
        """Measure each queued video in full, one at a time, while no job runs or waits."""
        from admet.engines.acquisition.camera.qc import _below_normal_priority

        _below_normal_priority()                    # the camera, the writer and the fluidics come first
        while not self._stop.is_set():
            with self._gate:
                while not self._stop.is_set() and (not self._analyses or self._job_active or self._queue):
                    self._gate.wait(0.5)
                if self._stop.is_set():
                    return
                item = self._analyses.pop(0)
                self.analysing, self._working = item, True
            try:
                self._analyse(item)
            except Exception as exc:
                item.entry.update(state="failed", error=str(exc), paused=False)
                self._save(item.job)
                log.exception("the analysis of %s failed", item.name)
            finally:
                with self._gate:
                    self.analysing, self._working = None, False
                    self._gate.notify_all()

    def _hold(self) -> None:
        """Called by the analysis before each frame: wait here while a job runs; stop when the agent does."""
        if not self._job_active and not self._stop.is_set():
            return
        with self._gate:
            if self._stop.is_set():
                raise AnalysisStopped()
            if not self._job_active:
                return
            item, paused = self.analysing, time.monotonic()
            self._working = False
            self._gate.notify_all()
            if item is not None:
                item.entry["paused"] = True
                say(f"analysis of {item.name} paused for job {self.current.name if self.current else ''}".rstrip())
            while self._job_active and not self._stop.is_set():
                self._gate.wait(0.5)
            if self._stop.is_set():
                raise AnalysisStopped()
            self._working = True
            if item is not None:
                item.paused_s += time.monotonic() - paused
                item.entry["paused"] = False
                say(f"analysis of {item.name} resumed at {item.entry.get('progress', 0):g}%")

    def _analyse(self, item: Analysis) -> None:
        from admet.engines.acquisition.camera.tags import read_recording_tag

        entry = item.entry
        tag = read_recording_tag(item.video) or {}
        fps = float(tag.get("acquisition_fps") or 0.0)
        from admet.core.runs import Run
        record = Run(item.folder).read()
        optics = {**(record.get("optics") or {}), **(tag.get("optics") or {})}
        entry.update(state="running", progress=0.0, paused=False)
        self._save(item.job)
        size = item.video.stat().st_size / 1e6 if item.video.is_file() else 0.0
        say(f"analysis of {item.name} started ({size:.0f} MB)")
        started = time.monotonic()
        try:
            result = self.analyse(item.video, fps, optics, self._hold, _Progress(item, started), keep=item.kept)
            entry["result_id"] = result.get("result_id")
            self._hold()
            info = self._write_analysis(item, result | {"first_frame_at": tag.get("first_frame_at"),
                                                        "channel_width_um": result.get("channel_width_um")
                                                        or optics.get("channel_width_um")},
                                        time.monotonic() - started - item.paused_s)
        except AnalysisStopped:
            from admet.core.full_analysis import kept_share

            kept = round(100 * kept_share(item.kept))
            entry.update(state="pending", progress=float(kept), paused=False)
            self._save(item.job)
            say(f"analysis of {item.name} kept at {kept} %, resumes on the next start")
            return
        except Exception as exc:
            log.exception("the analysis of %s failed", item.name)
            entry.update(state="failed", error=str(exc), paused=False)
            text = f"the full analysis of {item.name} failed, the video is kept: {exc}"
            if item.job is not None:
                item.job.warn(text)
            else:
                say(f"warning: {text}")
            self._save(item.job)
            return
        shutil.rmtree(item.kept, ignore_errors=True)
        with contextlib.suppress(OSError):
            item.kept.parent.rmdir()                  # when no other video's chunks are kept there

        entry.update(state="done", progress=100.0, paused=False, droplets=info["total_droplets"],
                     seconds=info["analysis_s"])
        entry["result_id"] = info.get("result_id")
        self._save(item.job)
        steady = info["steady"]
        say(f"analysis of {item.name} done in {info['analysis_s']:.1f} s: {info['total_droplets']} droplets, "
            f"{steady['rate_hz'] or 0:g} Hz, L/w {steady['l_over_w'] or 0:g}, CV of L {steady['cv_length_percent'] or 0:g} %"
            f" ({'steady window' if steady['found'] else 'whole recording'}); {len(info['steps'])} steps, {len(info['sequence']['groups'])} size groups,"
            f" alternation {info['sequence'].get('alternation_index') or 0:g}")

    def _write_analysis(self, item: Analysis, result: dict[str, Any], seconds: float) -> dict[str, Any]:
        """report2.png, tracks.csv, steps.csv (with the run's steps.json) and analysis.json (the last,
        as the mark the video is measured) in the run's folder; the summary. The steps are placed on
        the video by their wall-clock times against the video's first frame (result's first_frame_at),
        so a run of several segments gives each its own steps."""
        from admet.core.full_analysis import (duration_s, read_rows, read_steps, sequence_analysis, summarise,
                                              video_steps, write_steps, write_tracks)
        from admet.core.run_report import draw_analysis_report

        tracks, fps, frames = list(result.get("tracks") or []), float(result["fps"]), int(result.get("frames") or 0)
        rows = [row for row in read_rows(item.folder / "data.csv") if row.get("video") == item.video.name]
        scale = float(result.get("microns_per_pixel") or 0.0)
        width = float(result.get("channel_width_um") or 0.0) or None
        sizes = {"microns_per_pixel": scale or 1.0, "channel_width_um": width}
        document = read_steps(item.folder / "steps.json")
        steps = video_steps(document, result.get("first_frame_at"), duration_s(tracks, fps, frames))
        info = {"run": item.run, "video": item.video.name, "total_droplets": len(tracks), "frames": frames,
                "fps": fps, "microns_per_pixel": scale, "scale_source": result.get("scale_source", ""),
                "channel_width_um": width, **{key: result[key] for key in ("wall_px",) if key in result},
                "analysis_s": round(seconds, 2), "pipeline_frequency_hz": result.get("frequency_hz"),
                **summarise(tracks, rows, fps, frames, steps=steps, **sizes),
                "sequence": sequence_analysis(tracks, fps, frames, scale or 1.0)}
        result_id = result.get("result_id")
        directory = self.home.analyze_dir / "reports" / item.run / item.video.stem
        directory.mkdir(parents=True, exist_ok=True)
        info.update(result_id=result_id, report_path=directory.relative_to(self.home.root).as_posix())
        item.entry.update(result_id=result_id, report_path=info["report_path"])
        notes = [f"scale {scale:.4g} um/px from {info['scale_source']}",
                 f"{frames} frames at {fps:g} fps, analysed in {seconds:.1f} s"]
        written = [write_tracks(tracks, fps, directory / f"{item.stem}tracks.csv", **sizes),
                   draw_analysis_report(tracks, rows, fps, directory / f"{item.stem}report2.png",
                                        title=f"{item.run}  {item.video.name}  full analysis", frames=frames,
                                        notes=notes, steps=steps, **sizes)]
        if info["steps"]:
            written.append(write_steps(info["steps"], directory / f"{item.stem}steps.csv"))
        summary = directory / f"{item.stem}analysis.json"
        from admet.core.files import write_atomic
        write_atomic(summary, json.dumps(info, indent=1, default=str))
        return info

    def _save(self, job: Job | None) -> None:
        if job is not None and job.folder.is_dir():
            try:
                job.save()
            except OSError:
                log.warning("job.json of %s could not be written", job.id, exc_info=True)

    def _recover_analyses(self) -> None:
        """Queue each recorded video an earlier agent left unmeasured: a run's .avi without its
        analysis.json. The job that recorded it (the jobs index says) follows its analysis; a video
        no job recorded is measured into its run's folder alone; either goes once measured."""
        from admet.core.runs import RUN_ID

        runs = Path(self.home.runs_dir)
        if not runs.is_dir():
            return
        for job in self.jobs.values():
            for entry in job.analysis.values():
                if (entry["state"] in ("pending", "running") and
                        not (runs / entry["run"] / entry["video"]).is_file()):
                    entry.update(state="failed", paused=False, error="Recording missing on kernel restart")
                    self._save(job)
        owners = {run: job for job in self.jobs.values() for run in job.runs}
        for folder in sorted(runs.iterdir()):
            if not folder.is_dir() or not RUN_ID.fullmatch(folder.name):
                continue
            videos = [v for v in sorted(folder.glob("*.avi")) if not v.name.endswith(".part.avi")]
            encoding = set(_encodes(folder))
            several = len(videos) > 1 or any(folder.glob("*.analysis.json"))     # a sibling measured and gone
            for video in videos:
                stem = f"{video.stem}." if several else ""
                report = self.home.analyze_dir / "reports" / folder.name / video.stem / f"{stem}analysis.json"
                job = owners.get(folder.name)
                if report.is_file() and job:
                    with contextlib.suppress(OSError, ValueError, KeyError):
                        info = json.loads(report.read_text(encoding="utf-8"))
                        key = folder.name if not stem else f"{folder.name}/{video.name}"
                        job.analysis[key] = {"run": folder.name, "video": video.name, "state": "done",
                                             "progress": 100, "droplets": info["total_droplets"], "seconds": info["analysis_s"],
                                             "result_id": info.get("result_id"), "report_path": info["report_path"]}
                        self._save(job)
                if video.name in encoding or (folder / f"{stem}analysis.json").exists() or report.is_file():
                    continue
                job = owners.get(folder.name)
                self._queue_analysis(Analysis(folder.name, folder, video, stem, job,
                                              self.keep_videos or (job is not None and job.keep_video)))
                say(f"analysis of {folder.name}/{video.name} queued: left unmeasured when the agent last stopped")

    def watch_budget(self) -> None:
        """Read the sensors' volumes a few times a second; report usage without interrupting jobs."""
        while not self._stop.is_set():
            try:
                engine = self.service.engine("acquisition")
                word, _, _ = self.live.activity(self, engine)
                self.live.sample(word, engine)
                acquisition = getattr(engine, "_acquisition", None)
                if acquisition is not None and acquisition.is_alive():
                    volumes = {i: float(acquisition.get_volume(i)) for i in CHANNELS}
                    self.budget.update(acquisition, volumes)
            except Exception:
                log.debug("budget reading failed", exc_info=True)
            self._stop.wait(0.2)

    def status(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            state = self.service.state()
        current = self.current
        session: dict[str, Any] | None = None
        with contextlib.suppress(Exception):
            from admet.core.sessions import SessionStore

            latest = SessionStore.of(self.service).latest()
            session = latest and {k: latest[k] for k in ("id", "started_at", "reference_pressures", "rest_final")}
        return {"budget": self.budget.as_dict() | {"paused": self.budget.on_hold}, "session": session,
                "current": current.id if current else None, "waiting": current.waiting if current else "",
                "job": {"id": current.id, "name": current.name, "state": current.state, "waiting": current.waiting}
                if current else None, "rig": self.rig,
                "queued": [j.id for j in self._queue], "state": _plain(state),
                "analysis": self.analysis_status(),
                "jobs": [{"id": j.id, "name": j.name, "state": j.state} for j in list(self.jobs.values())[-20:]]}

    def analysis_status(self) -> dict[str, Any]:
        """How many videos wait for their full analysis, and the one under way."""
        with self._gate:
            queued, item = list(self._analyses), self.analysing
        current = None
        if item is not None and item.entry.get("state") not in ("done", "failed"):     # finished, still being cleared
            current = {"job": item.job.id if item.job else None, "run": item.run, "video": item.video.name,
                       "progress": item.entry.get("progress", 0.0), "paused": bool(item.entry.get("paused"))}
        return {"queued": len(queued), "pending": [i.name for i in queued], "current": current}

    def stop(self) -> None:
        """Stop: the analysis under way keeps its finished chunks and leaves (waited for a while)."""
        self._stop.set()
        with self._wake:
            self._wake.notify_all()
        with self._gate:
            self._gate.notify_all()
            if threading.current_thread().name != "AgentAnalysis":
                self._gate.wait_for(lambda: self.analysing is None, timeout=ANALYSIS_STOP_S)


def _encodes(folder: Path) -> dict[str, dict[str, Any]]:
    """The records of FOLDER's recordings not yet whole videos (their .video.json), by their video's name."""
    infos = {}
    for path in sorted(folder.glob("*.video.json")):
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        infos[str(info.get("video") or path.name.removesuffix(".video.json") + ".avi")] = info
    return infos


def _raw_bytes(info: dict[str, Any]) -> int:
    try:
        return int(info.get("frames_captured") or 0) * int(info.get("width") or 0) * int(info.get("height") or 0)
    except (TypeError, ValueError):
        return 0


def _video_span(video: Path, tag: dict[str, Any] | None) -> tuple[str, datetime, float, int] | None:
    """A video's name, the wall time of its first frame, its frame rate and frame count, from its tag."""
    tag = tag or {}
    try:
        first = datetime.fromisoformat(str(tag["first_frame_at"]))
        fps = float(tag.get("acquisition_fps") or 0.0)
        frames = int(tag.get("frames_written") or 0) or _frame_count(video)
    except (KeyError, TypeError, ValueError):
        return None
    return (video.name, first, fps, frames) if fps > 0 and frames > 0 else None


def _frame_count(video: Path) -> int:
    import cv2

    capture = cv2.VideoCapture(str(video))
    try:
        return int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) if capture.isOpened() else 0
    finally:
        capture.release()


def _write_data(timeline: Any, rows: list[dict[str, str]], spans: list[tuple[str, datetime, float, int]],
                out: Path) -> Path:
    """A run's timeline as CSV: seconds from its first row, the row's kind, every timeline column,
    and the video and frame taken at the row's wall time (empty outside every video)."""
    from admet.core.rundb import timeline_columns

    columns = timeline_columns(timeline)
    origin = next((float(row["elapsed_s"]) for row in rows if row.get("elapsed_s")), None)
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["t_s", "kind", *columns, "video", "frame"])
        for row in rows:
            elapsed = row.get("elapsed_s")
            t_s = f"{float(elapsed) - origin:.3f}" if elapsed and origin is not None else ""
            video, frame = _frame_at(row.get("timestamp", ""), spans)
            writer.writerow([t_s, "qc" if row.get("state") else "fluidics", *(row.get(c, "") for c in columns),
                             video, frame])
    return out


def _frame_at(timestamp: str, spans: list[tuple[str, datetime, float, int]]) -> tuple[str, Any]:
    """The video and the frame index taken at a "%H:%M:%S.fff" wall time; empty outside every video."""
    try:
        clock = datetime.strptime(timestamp, "%H:%M:%S.%f").time()
    except ValueError:
        return "", ""
    for name, first, fps, frames in spans:
        moment = datetime.combine(first.date(), clock)
        if moment - first > timedelta(hours=12):
            moment -= timedelta(days=1)
        elif first - moment > timedelta(hours=12):
            moment += timedelta(days=1)
        index = int((moment - first).total_seconds() * fps)
        if moment >= first and index < frames:
            return name, index
    return "", ""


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
            log.debug("%s %s", self.address_string(), fmt % args)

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
            if urlparse(self.path).path == "/live":
                from admet.kernel.live import PAGE
                return self._send(200, raw=PAGE.read_bytes(), kind="text/html; charset=utf-8")
            if not self._authorised():
                return
            parts = [unquote(p) for p in urlparse(self.path).path.strip("/").split("/") if p]
            try:
                if parts == ["live", "data"]:
                    plot = parse_qs(urlparse(self.path).query).get("plot") == ["1"]
                    return self._send(200, agent.live.snapshot(agent, plot))
                if parts == ["status"]:
                    return self._send(200, agent.status())
                if parts == ["commands"]:
                    from admet.kernel import commands

                    return self._send(200, [found.describe() | {"available": agent.can_run(found)}
                                            for found in commands.commands()])
                if parts == ["sessions"]:
                    from admet.core.sessions import SessionStore

                    limit = int(parse_qs(urlparse(self.path).query).get("limit", ["20"])[0] or 20)
                    return self._send(200, SessionStore.of(agent.service).list(limit))
                if len(parts) == 2 and parts[0] == "jobs":
                    job = agent.jobs[parts[1]]
                    since = int(parse_qs(urlparse(self.path).query).get("since", ["0"])[0] or 0)
                    return self._send(200, {**job.summary(lines=OUTPUT_LINES), "output": job.output[since:],
                                            "output_count": len(job.output)})
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "delivery":
                    from admet.kernel import delivery
                    job = agent.jobs[parts[1]]
                    with agent._gate:
                        available = agent._gate.wait_for(lambda: delivery.ready(job) or agent._stop.is_set(), timeout=15)
                    if not available or not delivery.ready(job):
                        return self._send(202, {"state": job.state})
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    try:
                        delivery.stream(agent, job, self.wfile,
                                        videos=parse_qs(urlparse(self.path).query).get("videos") == ["1"])
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return
                if len(parts) == 4 and parts[0] == "jobs" and parts[2] == "files":
                    found = agent.jobs[parts[1]].file(parts[3])
                    if found is None:
                        return self._send(404, {"error": f"no {parts[3]}"})
                    return self._file(Path(agent.home.root), found)
                if parts and parts[0] == "runs":
                    return self._file(Path(agent.home.runs_dir), "/".join(parts[1:]))
            except KeyError:
                return self._send(404, {"error": "no such job"})
            self._send(404, {"error": f"nothing at {self.path}"})

        def _file(self, root: Path, relative: str | Path) -> None:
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
                if len(parts) == 2 and parts[0] == "deliveries":
                    import zipfile
                    from admet.kernel.delivery import accept
                    try:
                        folder = accept(agent, self.rfile, int(self.headers.get("Content-Length") or 0), parts[1])
                    except (zipfile.BadZipFile, KeyError, TypeError, ValueError) as exc:
                        return self._send(400, {"error": str(exc)})
                    agent.jobs[parts[1]] = Job.saved(folder)
                    return self._send(200, {"received": parts[1]})
                if parts == ["jobs"]:
                    body = self._body()
                    if body.get("command"):
                        job = agent.submit_command(str(body["command"]), dict(body.get("args") or {}),
                                                   str(body.get("name") or ""), return_to=body.get("return_to"))
                    else:
                        job = agent.submit(str(body.get("script") or ""), str(body.get("name") or ""),
                                           keep_video=bool(body.get("keep_video")), return_to=body.get("return_to"))
                    return self._send(201, {"id": job.id, "delivery": f"/jobs/{job.id}/delivery"})
                if len(parts) == 2 and parts[0] == "commands":
                    from admet.kernel import commands

                    found = commands.get(parts[1])
                    if found.job:
                        return self._send(400, {"error": f"{found.name} runs as a job: POST /jobs with command and args"})
                    return self._send(200, _plain(found(agent, **dict(self._body().get("args") or {}))))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
                    return self._send(200, agent.cancel(parts[1]).summary())
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "continue":
                    return self._send(200, agent.proceed(parts[1], str(self._body().get("text") or "")).summary())
                if parts == ["estop"]:
                    for job in [agent.current] if agent.current else []:
                        job.cancel.set()
                    return self._send(200, _plain(agent.estop("emergency stop asked for over the network")))
            except KeyError:
                return self._send(404, {"error": "no such job"})
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            except RuntimeError as exc:
                return self._send(409, {"error": str(exc)})
            self._send(404, {"error": f"nothing at {self.path}"})

    return Handler


def start(agent: Agent) -> None:
    """The agent's worker, its budget watch and its analysis started, each a daemon thread."""
    from admet.kernel.delivery import dispatch
    from admet.kernel.generation_window import watch_windows
    for target, name in ((lambda: dispatch(agent), "AgentDelivery"), (agent.worker, "AgentWorker"), (agent.watch_budget, "AgentBudget"),
                         (agent.analyser, "AgentAnalysis"), (lambda: watch_windows(agent), "GenerationWindow")):
        threading.Thread(target=target, name=name, daemon=True).start()


def serve(agent: Agent, host: str = "0.0.0.0", port: int = 8765) -> ThreadingHTTPServer:
    """The agent's server, its worker, its budget watch and its analysis started; the server, for shutting down."""
    server = ThreadingHTTPServer((host, port), handler_for(agent))
    start(agent)
    threading.Thread(target=server.serve_forever, name="AgentHTTP", daemon=True).start()
    return server
