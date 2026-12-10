# ADMET 0.3: the kernel

ADMET 0.3 makes the agent the core of the program. One kernel runs commands as
jobs, keeps the queue, the sessions, the guards and the analyses; the console,
HTTP, the Qt control window and the web analyze page are fronts on it. Analysis
is a job like a rig run, and videos, image sets and live bursts go through one
pipeline. Settings are inferred from what is recorded; the user corrects by
example.

## The command line

```
admet serve [--gui control|analyze] [--home H] [--host] [--port] [--token] [--simulated] [--temp]
admet control   = admet serve --gui control
admet analyze   = admet serve --gui analyze
admet exec <command> [args] [--rig URL]     one shot on a kernel, prints the result
admet install-sdk
```

`serve` starts the kernel with the console on stdin/stdout and HTTP, and says
at start exactly what it serves: `rig` (a camera and fluidics opened, or
`--simulated`) or `analysis only` (no instruments), the home, the address and
whether the home is temporary. `--gui` attaches a window in the same process.
A one-shot `admet exec <command>` talks to a running kernel (`--rig`), else
starts one in process for that command. No aliases: `agent`, `describe`,
`rig`, `export` and `export-run` are gone.

Nothing about a run is a `serve` option. The liquid budget is set in `setup`
(and `set budget` on a running kernel) and kept with the session; whether a
video is kept after its analysis is an option of `analyse` and of the analysis
settings, not of the kernel.

`--home` is the folder the kernel works in (admet.db, runs/, jobs/, logs/;
default `ADMET_HOME` or `~/.admet`); `--host` is the network interface HTTP
listens on (`127.0.0.1` for this machine only, `0.0.0.0` for the network).

## Packages

```
admet/
  kernel/
    service.py    the engines behind one Service (from core/service.py)
    commands.py   the registry: typed command functions; parsers, HTTP schema
                  and GUI forms derive from them (from rig_commands' add_job_commands)
    jobs.py       queue, run, cancel, resume, progress, output (from agent.py)
    guards.py     one worker, a list of checks (from stepped's guards)
    words.py      the word lists and the ids (done)
    jobs.py       queue, run, cancel, resume, progress, output (from agent.py); the index (done)
    sessions.py   SessionStore (done, in core/sessions.py for now), rig settings, chip, sensor offsets
    analysis.py   analysis jobs: queue of samples, chunked and resumable (from AgentAnalysis)
  acquisition/    camera, fluidics, recording, live QC (engines/acquisition as is)
  analysis/
    source.py     frames with metadata: a video, a field set (Cytation), a burst
    scene.py      inferred: walls -> scale, region, fps, exposure, channel, chamber, grid
    segment/      outline.py, caps.py, cellpose.py: masks per frame, same in and out
    measure.py    one property set per object, blur-corrected
    track.py      only when the frames are a sequence
    gate.py       rules in property space; inferred defaults; "exclude like this"
    summarize.py  groups (step, field, window) -> statistics and excluded fractions
    report.py     grid, report, report2, tables (core/run_report, thumbnails)
    store.py      objects, gates, summaries per sample (core/rundb)
  fronts/
    console.py    lines or JSON lines on stdin/stdout
    http.py       the API (agent's HTTP) with the analysis endpoints
    web/          analyze (ui/analyze*)
    qt/           control (ui/control*)
  commands/       the commands themselves: rig (stepped, reference, wash, setup, view),
                  analysis (analyse, report, gate), service (status, jobs, cancel, fetch, sessions)
  cli.py
```

## Commands

A command is a function with typed arguments and a docstring:

```python
@command("stepped", needs="rig")
def stepped(ctx: Context, steps: list[Triple], mode: Mode = "pressure", hold_s: float = 10.0,
            record: bool = True, guards: bool = True, label: str = "stepped") -> Result: ...
```

From this one definition come the console and CLI parsers, the HTTP request
schema, the one-shot client and the GUI form. `needs` says what the kernel must
have (rig, camera, nothing); `help` lists what this kernel can run. Every
command runs as a job: queued, cancellable, with output, files and a result.

Implemented (`admet.kernel.commands`): the `@command` decorator and the
registry; parsers, `GET /commands` and `POST /jobs {"command", "args"}` derived
from the signature (`int`, `float`, `str`, `bool` as `--flag/--no-flag`,
`Literal` choices, `Triple`, `Steps`, `Numbers`, `Source`, `X | None`;
parameters before `*` positional, `Annotated[..., "help"]` for the help); the
rig's commands `stepped`, `reference`, `wash`, `setup`, `view` and `run` as
jobs (the one-line script `RESULT = command("stepped", ...)`, kept as the job's
`script.py`), the service commands `status`, `jobs`, `sessions`, `cancel`,
`estop` and `continue` run at once (`POST /commands/<name>`); the console's
`help` and the one-shot client (`admet.kernel.client`, which replaced
`tools/rig.py`) come from the registry; a command that `needs` the rig is
refused on an analysis-only kernel. Still to come: the analysis commands as
jobs, the GUI form, jobs that survive a restart.

## Jobs

What the agent does today, unchanged: a queue, one job at a time, output to the
console and the job folder, files fetched by clients, `wait_for_user` for the
person at the rig, cancel and emergency stop. New: jobs survive a restart (the
index is on disk), analysis jobs are the same kind of job (they yield to rig
jobs frame by frame, as now), and a job's result carries the guard events.

Implemented: the jobs index is the `jobs` table of `admet.db` (id, name, state,
runs, submitted, started, ended), written when a job is taken, started and
ended; a kernel that starts reads it back, so `jobs` lists the earlier kernels'
jobs too, and a job the last kernel left queued or running is marked
`cancelled` with the reason (the rig is not driven again on its own). The job
folder, `jobs/<id>/`, keeps `job.json` (with `runs`, the word of the run it
opened) and `script.py` and whatever the script wrote to `out`, nothing copied;
the run's files are served from the run's folder and listed among the job's
(`GET /jobs/<id>` `files`, `GET /jobs/<id>/files/<name>`; `GET /runs/<word>/`
for the folder itself). Still to come: the analysis commands as jobs, the guard
events in every result.

## Guards

One worker. It subscribes to the streams a run produces (frames and live QC,
fluidics readings, recording statistics) and evaluates a list of checks at one
cadence. A check is data:

```
field       what is watched (walls, scale, fps, qc_drops, pressure, flow, rate, budget)
reference   the session's value, the set point, or the run's own first seconds
condition   the comparison and its limit
hold_s      how long it must hold before it trips
action      warn | pause-and-ask | repeat-step | stop-at-rest
```

The checks, with the defaults proposed:

| # | Check | Limit | Hold | Action |
|---|---|---|---|---|
| 1 | walls moved | > 8 px | 3 s | pause-and-ask, repeat step |
| 2 | scale changed | > 2 % (re-referenced after an accepted window) | 3 s | pause-and-ask, repeat step |
| 3 | walls or camera lost | none seen | 2 s | pause, rest, reconnect, repeat step |
| 4 | frame rate below the camera's | < 95 % | 2 s | warn, then stop-at-rest |
| 5 | QC bursts dropped | > 10 % | 5 s | warn |
| 6 | pressure off its set point | > 2 mbar after settling | 3 s | warn |
| 7 | flow drift within a step | > 5 % at constant pressure | a step | warn |
| 8 | drift between runs | ratio off by > 10 % | drift check | pause-and-ask |
| 9 | backflow or no flow | < 0 or ~0 with pressure set | 3 s | warn |
| 10 | rest not reached | end check off | 15 s | hold, then warn |
| 11 | budget spent | limit | - | stop |
| 12 | rate collapse | < 50 % of the step's start, or CV > 20 % | 3 s | warn, optional skip |

`--no-guards` turns the worker off; a session may keep its own list.

## Analysis

One object model. Everything detected is an object with the same properties
(L, W, d_eq, area, shape, intensity, position, speed when tracked), a class
(droplet, satellite, bubble, merged, fragment, inclusion) and an optional parent
(an inclusion belongs to a droplet). Outline, caps and Cellpose are segmenters:
masks in, masks out. Measurement, classes, gates and statistics are shared, so
a rig video and a Cytation field set go through the same `analyse` command.

Inference, not configuration. The scene comes from what is recorded: walls give
the scale of a video, the grid or scale bar the scale of images; the recording
tag gives fps and exposure, hence the blur correction; the session gives the
channel width and the region; the size mode gives the default size window; L/w
chooses outline or caps. A sample keeps its inferred scene, its gates and at
most a few overrides. The per-row settings of analyze go away.

Gating by example. Detection stores every object once. A gate is a rule in
property space, saved with the sample and applied when summarizing, so a gate
never re-runs detection. Selecting an object shows its properties; "exclude
objects like this" writes a rule the user can read and edit. Every summary
reports what each gate excluded, by count and by volume. Defaults come from the
scene; corrections by example refine them and can become the defaults for the
next sample of the same setup.

## Data

The run folder is the record, and a run's id is a word.

**A run is one command execution** (one job: a `stepped`, a `reference`, a
script), whatever it recorded: a run that paused and resumed holds every
recording segment inside it (`steps.json` says which step is in which segment).
0.2 opened a run per recording, so one command with five camera pauses left six
run folders; 0.3 opens the run when the command starts and attaches each
recording to it. The same command run twice is two runs, grouped by label only
where they are shown.

Implemented: the kernel tells the service which job runs (`begin_job`,
`end_job`); the job's first `start_recording` opens `runs/<word>/` with its
record (kind `command`, the job's id, the label, the session's id, the camera
and the optics in force) and every further recording of the job attaches to it
as a segment, `<word>-<n>.avi` with its `.video.json` tag, the record's
`recordings` listing them. A recording without a job (the control window) is a
run of its own, `<word>-1.avi`; a protocol run is one too. `steps.json` goes
into the run's folder (its `segments` name each segment's recording id and
video), and so do `data.csv`, `report.png`, the grids (`grid.png`, or
`<word>-<n>.grid.png` for several segments) and the full analysis, one per
segment (`<word>-<n>.analysis.json`, `tracks.csv`, `report2.png`, `steps.csv`,
the steps placed on each segment by their wall-clock times). Reports are titled
by the word; the console, `status`, `jobs` and the analyze page name runs by it.

**Ids.** A run gets one unused word from a fixed list shipped with ADMET (the EFF
short word list 1: 1296 words of 3-5 letters chosen to be typed, heard and told
apart: `acorn`, `cider`, `otter`); a session a word from a second list (the EFF
short word list 2.0, longer words with unique three-letter prefixes), so the
two never look alike. Ids are case-insensitive and unique in the home; once a
list is used up a digit follows (`otter2`); a command's name is never an id.
The label, the time, the session, the job and everything descriptive live
inside the record, never in the name. Old runs keep their long folder names as
ids. Implemented in `admet.kernel.words` (`new_run_id`, `new_session_id`), the
lists shipped as data in the package.

**The home.** One database and the records:

```
<home>/
  admet.db        runs index and records, sessions, jobs, rig settings
                  (sources and roots join it with the next phase)
  runs/<word>/    run.db (record + timeline), the recordings (one or more videos
                  with their tags, <word>-<n>.avi), steps.json, data.csv, grid
                  and reports, the full analysis per segment
  jobs/<id>/      job.json (runs: [word]) and script.py, for agents and side
                  clients; files are fetched from the run folders
  logs/           agent.log
  protocols/      the control window's saved protocol definitions
  analyze/        registry.json and results/ until the next phase folds them in
```

`admet.db` holds the tables `runs` (`run_id`, `label`, `started`, `session`,
`state`, `folder`, `recordings`, and `body`, the record; the index columns are
refreshed from the record at every write), the keyed `fluidics` and `qc`
timeline tables, `experiments`, `sessions` (as `SessionStore` has them, the id
a word, `details` the whole record as JSON), `jobs` (id, name, state, runs,
submitted/started/ended) and `settings` (the rig's settings by key, JSON
values). `run.db` stays the sealed per-run copy of the record and the
timeline. `control/`, `data/` and `agent/` are gone; `analyze/` stays until the
next phase, its default root `<home>/runs`. Copying `runs/` carries everything;
a missing index is rebuilt by scanning the folders at the service's start
(`RunStore.rebuild`: every folder with a `run.db` the index lacks, record and
timeline read back).

**Converting a home of 0.2** is done once, by hand; nothing in the code reads
the old layout. Where each old file goes:

| 0.2 | 0.3 |
|---|---|
| `data/control.db` | `admet.db` (the same `runs`, `fluidics`, `qc` and `experiments` tables; the `runs` table gets its index columns) |
| `control/agent.db` | the `sessions` table of `admet.db`, each session under a word (its old number is gone) |
| `control/rig.json` | the `settings` table of `admet.db`, one row per key |
| `data/runs/<id>/` | `runs/<id>/`; the folder's name stays its id |
| `data/protocols/` | `protocols/` |
| `agent/jobs/<id>/` | `jobs/<id>/` (the `jobs` table indexes them); the copies of the runs' files in them may be deleted |
| `agent/agent.log*` | `logs/` |
| `analyze/` | stays |
| `data/runs/fluidics/` (an empty folder 0.2 left) | delete it |

With the kernel stopped:

```python
import json, shutil, sqlite3
from pathlib import Path

from admet.core import rundb
from admet.core.home import AdmetHome
from admet.core.sessions import SessionStore
from admet.kernel.jobs import JobStore

home = Path("~/.admet").expanduser()
shutil.move(home / "data" / "control.db", home / "admet.db")
for old, new in (("data/runs", "runs"), ("data/protocols", "protocols"), ("agent/jobs", "jobs")):
    if (home / old).exists():
        shutil.move(home / old, home / new)
(home / "logs").mkdir(exist_ok=True)
for log in (home / "agent").glob("agent.log*"):
    shutil.move(log, home / "logs" / log.name)
shutil.rmtree(home / "runs" / "fluidics", ignore_errors=True)

connection = sqlite3.connect(home / "admet.db")                 # the runs table's index columns
with connection:
    for column in rundb.INDEX_COLUMNS:
        connection.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
connection.close()
for run_id in rundb.run_ids(home / "admet.db"):
    rundb.update_record(rundb.locator(home / "admet.db", run_id), lambda record: record)

AdmetHome(home).update_rig(**json.loads((home / "control" / "rig.json").read_text()))

old = sqlite3.connect(home / "control" / "agent.db")
old.row_factory = sqlite3.Row
sessions = SessionStore(home / "admet.db")
for row in old.execute("SELECT * FROM sessions ORDER BY id"):
    sessions.add(**{name: json.loads(row[name]) if name in sessions.JSON and row[name] is not None else row[name]
                    for name in sessions.COLUMNS})
old.close()

jobs = JobStore(home / "admet.db")
for path in sorted((home / "jobs").glob("*/job.json")):
    saved = json.loads(path.read_text())
    jobs.save({"id": path.parent.name, **{key: saved.get(key) for key in ("name", "state", "runs", "submitted_at",
                                                                             "started_at", "ended_at")}})
shutil.rmtree(home / "control")
shutil.rmtree(home / "data")
shutil.rmtree(home / "agent")
```

The runs keep their long names; new runs get words. The copies of `grid.png`,
`data.csv` and the analyses in the old job folders are the runs' own files
twice: delete them or leave them, the kernel reads neither.

**Sources.** A source is any folder of data about a run: the rig video inside
the run folder, or an external folder such as an EVOS export. Sources are never
copied; the database links them. A folder whose name starts with a run id is
assigned to that run when a root is scanned (`otter_ns.2026-12-08-18-45-33/` is
source `ns` of run `otter`); its layout and scale come from the images' own
metadata. A folder without a run id in its name is listed as unassigned until it
is assigned, once, in analyze or with `admet assign <folder> <run>`. A source
carries a free-text note and nothing else.

**Results** live under the run, `runs/<word>/analysis/<source>/`: every object
detected once, the gates, and summaries per step; on-chip and off-chip numbers
of one run sit together because they share the key.

**Sessions and runs.** A session is a row (chip, A, rest, camera scale, budget,
time); a run carries its session's id and nothing else is stored twice. The
analyze runs page lists runs with their session and their sources, filters by
session, label and date, and compares runs side by side on the measured values
(flows, phi, rate, L/w, CV), which is what makes runs of different sessions and
chips comparable.

## Phases

0. Guards as one worker with the check list; `--no-guards` kept.
1. The command line above; the registry; `serve` with `--gui`; analysis
   commands as jobs; the one-shot client replaces tools/rig.py; jobs survive a
   restart.
2. Ids and one index (words, admet.db, the flat home, one run per command, the
   conversion by hand: done); then sources (the registry as runs + sources +
   unassigned, `admet assign`, `analyse <run> [--source]` as a job, the analyze
   runs page).
3. The analysis package: source, scene, segmenters, measure, gate, summarize,
   store; Cellpose joins as a segmenter; the per-row settings removed; analyze
   reads objects and gates.
4. Gating by example in analyze; excluded fractions in every report; learned
   defaults.
5. The GUI as a client of the kernel; one process model.

Each phase keeps what works today working; the simulated kernel runs the rig
side end to end in tests.
