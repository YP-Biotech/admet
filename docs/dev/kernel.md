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

`--home` is the folder the kernel works in (data/runs, control/agent.db,
agent/jobs; default `ADMET_HOME` or `~/.admet`); `--host` is the network
interface HTTP listens on (`127.0.0.1` for this machine only, `0.0.0.0` for
the network).

## Packages

```
admet/
  kernel/
    service.py    the engines behind one Service (from core/service.py)
    commands.py   the registry: typed command functions; parsers, HTTP schema
                  and GUI forms derive from them (from rig_commands' add_job_commands)
    jobs.py       queue, run, cancel, resume, progress, output (from agent.py)
    guards.py     one worker, a list of checks (from stepped's guards)
    sessions.py   SessionStore, rig settings, chip, sensor offsets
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

**Ids.** A run gets one unused word from a fixed list shipped with ADMET (the EFF
short word list: 1296 words of 4-5 letters chosen to be typed, heard and told
apart: `acorn`, `cider`, `otter`); a session a word from a second list, so the
two never look alike. Ids are case-insensitive and unique in the home; once a
list is used up a digit follows (`otter2`). The label, the time, the session,
the job and everything descriptive live inside the record, never in the name.
Old runs keep their long folder names as ids.

**The home.** One database and the records:

```
<home>/
  admet.db        runs index, sessions, jobs, rig settings, sources and roots
  runs/<word>/    run.db (record + timeline), the recordings (one or more videos
                  with their tags), steps.json, data.csv, grid and reports,
                  analysis/<source>/ for every source
  jobs/<id>/      optional: job.json (runs: [...]) and script.py, for agents and
                  side clients; files are fetched from the run folders
  logs/
```

`control/`, `data/`, `analyze/` and `agent/` are gone; `admet migrate <home>`
converts an existing home once. Copying `runs/` carries everything; a missing
index is rebuilt by scanning the folders.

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
2. Ids and one index (words, admet.db, the flat home, `admet migrate`); then
   sources (the registry as runs + sources + unassigned, `admet assign`,
   `analyse <run> [--source]` as a job, the analyze runs page).
3. The analysis package: source, scene, segmenters, measure, gate, summarize,
   store; Cellpose joins as a segmenter; the per-row settings removed; analyze
   reads objects and gates.
4. Gating by example in analyze; excluded fractions in every report; learned
   defaults.
5. The GUI as a client of the kernel; one process model.

Each phase keeps what works today working; the simulated kernel runs the rig
side end to end in tests.
