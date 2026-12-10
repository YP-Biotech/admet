# Command line

Everything starts from one command, `admet`. It runs one program, the kernel, and
puts a window on it when asked.

```text
admet serve [--gui control|analyze] [--home PATH] [--host HOST] [--port 8765] [--token TOKEN]
            [--simulated] [--temp] [--analyze-port 8080]
admet control  [--home PATH]                                  = admet serve --gui control
admet analyze  [--host HOST] [--port 8080] [--home PATH]      = admet serve --gui analyze
admet install-sdk [--version TAG] [--force]
```

The commands of 0.2 that are gone: `agent` (it is `serve`), `describe`, `rig`,
`export` and `export-run`.

## admet serve

Runs the kernel: a console on its own terminal, HTTP for other computers on the local
network, one queue of jobs, and the full analysis of what the jobs record while no job
runs. With a camera or Fluigent instruments it can open, or with `--simulated`, the
rig's commands are available; without them the jobs that need the rig fail and the
analysis works. Nothing is probed in a way that holds a device. The start banner says
plainly what this kernel is, one line each: `serves` (`rig: 1 Basler camera(s), 3
Fluigent instrument(s)`, `rig, SIMULATED`, or `analysis only (no instruments)`), `home`
(the folder, and `temporary` with `--temp`), `http` (the address, and the token when one
was made for this start), `gui` (the window attached, or none), `log` and `budget`.

```bash
uv run admet serve --token <secret>                       # every request must carry the token
uv run admet serve --token <secret> --simulated --temp    # no hardware, nothing kept: a test on any computer
uv run --extra control admet serve --gui control          # the control window beside it
uv run --extra analyze admet serve --gui analyze          # the analyze page beside it
```

| Option | Default | Meaning |
|---|---|---|
| `--gui` | none | A window on this kernel: `control`, the Qt control window, or `analyze`, the analyze page |
| `--home` | `ADMET_HOME` or `~/.admet` | The folder the kernel works in: `data/runs`, `control/agent.db`, `agent/jobs`; see [the home](../control/overview#the-home) |
| `--host` | `0.0.0.0` | The network interface HTTP listens on: `127.0.0.1` for this machine only, `0.0.0.0` for the network |
| `--port` | `8765` | The kernel's HTTP port |
| `--token` | `$ADMET_AGENT_TOKEN` | The token every HTTP request must carry; when neither is given one is made for this start and printed |
| `--simulated` | off | A simulated camera and simulated Fluigent instruments; no hardware is touched |
| `--temp` | off | A fresh temporary home, deleted when the kernel stops (not with `--home`) |
| `--analyze-port` | `8080` | The analyze page's port, with `--gui analyze` |

`--gui control` opens the control window in the same process, on the kernel's own
service, so the window and the jobs share one camera and one Fluigent; the console
and the HTTP keep answering while the window is open, and closing the window stops
the kernel. `--gui analyze` serves the analyze page on its own port beside the
kernel's HTTP and prints both addresses; Ctrl+C stops both. Each needs its extra,
`control` or `analyze`.

Nothing about a run is a `serve` option. The liquid budget is the kernel's default
(oil 4000, M1 700, M2 700 µL) and every video is removed after its full analysis;
both become options of the run commands and of `setup` in a later step.

`--simulated` runs every job on a simulated camera and simulated Fluigent instruments, without
touching any hardware: the built-in commands need no `simulated=True`. The camera gives Mono8 frames
of an empty straight channel (two dark walls 50 px apart, centred in the 320×80 region at offset
(0, 0) of a 640×480 sensor) at 3640 frames a second (fewer on a taller region), so live view,
recordings, frame grids and the full analysis run as on the rig; a wash keeps the simulated M units on
water, as they have no IPA table. `--temp` gives the kernel a fresh temporary home (`admet-temp-…` in
the system's temporary folder), deleted when it stops (Ctrl+C, a kill, a crash as far as
possible): runs, videos, `agent.db`, the jobs and `agent.log` go with it. It does not go with
`--home`. With both, the temporary rig settings start with the camera at 320×80, offsets (0, 0),
and the optics of a 125 µm channel at 2.5 µm/px, so the camera steps work at once. The start
banner says SIMULATED and names the temporary home.

### Jobs

Each job is a Python script, run one at a time with the rig's ADMET service as `service`,
a folder of its own as `out`, `check()` to stop when the job is cancelled, and `RESULT` for
what it hands back; its printed lines and the warnings of its log come back with it, and the
script is kept with the job under `agent/jobs/`. `tools/rig.py` sends one and follows it:

```bash
export ADMET_RIG_URL=http://<rig ip>:8765 ADMET_RIG_TOKEN=<secret>
uv run python tools/rig.py session etrack            # a new session folder for the jobs after it
uv run python tools/rig.py run tools/newtest.py      # output as it comes, files into the session's folder
uv run python tools/rig.py fetch <job> --wait-analysis   # its files once its videos are measured in full
uv run python tools/rig.py status                    # what runs, the liquid left, the analysis queue
uv run python tools/rig.py estop                     # zero every channel, stop the job
```

Each job's files go to `rig_jobs/<session>_<YYYYmmdd_HHMMSS>/<name>_<job id>/` on the Mac, for
example `rig_jobs/etrack_20260612_081345/setup_20260612_081456_3e41d6/`. Every `setup` starts a
new session folder, named by `--session NAME` (`session` by default), and so does
`tools/rig.py session NAME`; `rig_jobs/.current_session` holds the path of the current one, and
every later job (run, stepped, wash, view, run-reference, fetch) goes into it. The first job with
no session yet starts `session_<time>`. A job's name is `--name`, else the command's (the script's
name for `run`). `fetch` writes into the job's folder wherever it already is under `rig_jobs`
(older jobs in `rig_jobs/<id>/` too), else into the current session's. `--out` sets another root
than `rig_jobs`; folders already there are never moved.

The rig's usual jobs are built in: a job script sees them as `rig`, so a job is one line
(`RESULT = rig.stepped(steps=[(790, 410, 520), (790, 360, 470)], hold_s=10)`), and `tools/rig.py`
has a command for each:

```bash
uv run python tools/rig.py stepped --pressures "790,410,520;790,360,470" --hold 10
uv run python tools/rig.py stepped --flows "300,40,40;300,60,60" --hold 30 --method outline
uv run python tools/rig.py stepped --pressures "790,410,520" --no-guards   # no run guards
uv run python tools/rig.py wash                      # --ipa 300,80,80 --ipa-s 60 --dry 2000,2000,2000 --dry-s 120
uv run python tools/rig.py setup --session etrack    # the session: camera, priming, reference, rest
uv run python tools/rig.py run-reference --hold 30   # the session's reference pressures, recorded
uv run python tools/rig.py view --minutes 3 --method caps
uv run python tools/rig.py sessions --limit 5        # the session setups kept on the rig, newest first
uv run python tools/rig.py continue <job>            # the person at the rig has done what the job waits for
uv run python tools/rig.py continue <job> "31,21,36" # ... with what they would type at the rig
```

- **stepped** connects the camera (the rig's saved settings and offsets at 320×80, live QC by
  `caps` or `outline`) and the fluidics on the rig's calibration, records one video from a second
  before the first step to a few seconds after rest, holds each step's three pressures (mbar) or
  flows (µL/min) for `--hold` s, and prints each step's mean pressures and flows over its last 5 s.
  It always ends at rest, even when cancelled or failing: the latest session's rest pressures, or
  37/25/40 mbar oil/M1/M2 when the rig has no session. In a job a step may be `"A"`, the latest
  session's reference pressures (`rig.stepped(steps=["A", (790, 410, 520)])`). Each step's name,
  values, start and end go to the job's `steps.json`: `started_at`/`ended_at` on the rig
  computer's wall clock, the clock the run's timeline and the video's first frame are stamped on,
  and `start_s`/`end_s` in seconds from the recording's start.
- **wash** pauses the liquid budget, runs IPA (every channel on the IPA table) at 300/80/80 µL/min
  for 60 s, zeroes the flows and waits for the person at the rig to put each channel on an empty
  tube, dries at 2000 mbar for 120 s, then sets every channel to 0 and releases the fluidics.
- **view** puts the chip at rest, says whether the pressures hold there, and opens a live window
  on the rig's screen for `--minutes`: the frame, the walls, what the QC method finds, droplets per
  frame and a rough rate. Esc or closing the window ends it; the last frame and 64 consecutive
  frames (`view_burst.npy`) come back with the job.
- **run-reference** (`rig.reference(hold_s=30)` in a job) is a stepped run of one step, the
  latest session's reference pressures, held for `--hold` s and recorded, then back to its rest.

### Run guards

`stepped` and `run-reference` run the guards by default; `--no-guards`
(`guards=False` in a job, the same in the kernel's console) turns them off. One worker watches the
streams a run produces (the live frames, the camera's frame count, the live QC, the fluidics'
readings, the liquid budget) and evaluates a list of checks five times a second. A check is off
while its condition holds; it trips once off for its hold without a break, and a return within the
limit resets it. Every trip is an event in the result and in `steps.json` (`guard_events`: the
check, when, the value, the limit, the step). The actions: `warn` says one console line per trip
(`guard: flow drift on M1: 40.0 -> 37.0 uL/min (-7.5 %)`); `pause_and_ask` rests the chip, stops
the recording's segment and asks at the rig (Enter goes on, `cancel` ends the job; no answer in
10 min ends it at rest, `cancelled`); `repeat_step` runs the interrupted step again after the
pause (without it the run goes on with the next step); `stop_at_rest` ends the run at rest with
the reason (`cancelled`).

| # | Check | Limit | Hold | Action |
|---|---|---|---|---|
| 1 | `walls` moved | > 8 px | 3 s | pause and ask, repeat the step |
| 2 | `scale` changed (the walls' spacing) | > 2 % | 3 s | pause and ask, repeat the step |
| 3 | `frames`: walls or camera lost | none seen | 2 s | pause, rest, reconnect, repeat the step |
| 4 | `fps` below the camera's rate | < 95 % | 2 s | warn, then stop at rest |
| 5 | `qc_drops`: QC bursts dropped | > 10 % | 5 s | warn |
| 6 | `pressure` off its set point | > 2 mbar, 5 s after it is set | 3 s | warn |
| 7 | `flow` drift within a step (by pressure) | > 5 % of the step's first flows | 3 s | warn |
| 8 | `drift` between runs | ratio off by > 10 % | drift check | pause and ask |
| 9 | `backflow` or no flow with pressure set | < 1 µL/min | 3 s | warn |
| 10 | `rest` not reached after the run | > 5 mbar off | 15 s | hold, then warn |
| 11 | `budget` spent | the job's limit | - | stop (the kernel's) |
| 12 | `rate` collapse / `cv` | < 50 % of the step's first rate; CV > 20 % | 3 s | warn |

- **The camera** (recorded runs, checks 1 to 3). Several times a second the two channel walls are
  found on the live frames (the background of the last 5 frames, 0.1 s apart). Their reference is
  measured by the worker itself over the first 2 s of the first phase with flow (the drift check's
  warm-up, or the first step) and said with the session's walls beside it (`guard: walls at 15.2
  and 65.1 px, 49.9 px apart (the session's 15.0 and 65.0: scale -0.2 %)`): the session's walls
  were found at rest, where droplets sitting in the channel pull them inward by a few percent, so
  they are not what a run compares against. On a trip the step stops, the chip goes to rest, the
  recording's segment is stopped and kept, and the console says what moved (`camera moved: top
  wall +9 px, bottom wall +9 px, scale +0.0 %`, or `camera lost: no walls found`). Setup's region
  window opens on the rig (arrows move the region, Enter or Esc accepts); the new offsets go to the
  rig's camera settings and the walls to the rig's optics and the session's. For a lost camera the
  camera is reconnected first, and the window opens only when the region still shows no walls.
  Then a new segment is recorded: 15 s at the interrupted step's values (over its first 2 s the
  worker measures the walls' reference again, so the new position does not re-trip), and the step
  again from its start. A window not accepted in 10 min ends the job at rest (`cancelled`, with
  the reason). Each segment is a run of its own (its own video, grid, `data.csv`, `report.png` and
  full analysis); in `steps.json` each step names its `segment` and video, the cut-short one is
  named `step N (interrupted)`, and `pauses` keeps when, why, the step, and the walls before, at
  the trip and after.
- **Drift check** (check 8; runs by pressure with a session; flow runs skip it). Before the steps,
  and recorded: 15 s at the session's reference pressures A (a warm-up), then 15 s at the session's
  reference flows (300/40/40 µL/min unless setup kept others) by flow. The mean pressures of its
  last 5 s are "A now". Each channel's ratio is r = (A now − rest) / (A session − rest), and every
  step's pressure p is run as rest + r·(p − rest), so A becomes A now. A now, the ratios and the
  corrected steps are printed and go to the result and to `steps.json` (`drift`). When any ratio is
  more than 10 % from 1 the chip goes to rest and the job waits at the rig: Enter goes on with the
  corrected steps, `cancel` ends it; no answer in 10 min ends the job at rest (`cancelled`).
- **The fluidics** (checks 6, 7, 9, 10). The flow drift's reference is the step's own flows, the
  mean over 2 s once 3 s have passed since the step was set; the backflow check watches the
  channels with pressure above their rest (by flow, those with a flow set); after the run the
  pressures get up to 15 s to reach the rest before the worker warns.
- **The limits** are settable: in a job `guards` may be a dict by check name, a number for the
  limit or a dict with any of `limit`, `hold_s`, `settle_s`, `action`, `then`, and `False` drops
  the check (`rig.stepped(steps=[...], guards={"walls": 12, "cv": False})`); a session keeps its
  own under `guards` in its details, applied first.

### Session setup

**setup** (`rig.session_setup(...)`) is the session setup, done with the person at the rig. Each
phase is announced on the kernel's console; each wait is Enter there (or
`tools/rig.py continue <job>`), and each window ends with Esc or by closing it:

1. The fluidics connect on the rig's calibration.
2. Camera position. A live window of the full sensor (640×480) shows the 320×80 region runs
   record, drawn at the rig's saved offsets, until Esc (`--position-min`, 10 min at most). The
   camera then records that region and a second window (3× larger) shows it live with the two
   walls found, their rows and spacing, µm/px (the channel's width over the spacing) and whether
   both walls are inside with a margin. The arrow keys move the region by the camera's offset step
   (16 px when it reports none); Enter or Esc accepts (`--roi-min`, 10 min at most). The offsets
   go to the rig's camera settings and the walls' scale to its optics (method `walls`).
   `--no-camera` skips this phase and the camera check (7).
3. Prime 1, the tubing not yet on the chip: L at 100 µL/min, then M1 at 50, then M2 at 50
   (`--prime`), each started and stopped by Enter, the other channels at 0 mbar.
4. A wait while the tubing is attached to the chip.
5. Prime 2: the same sequence, the other channels held at zero flow so they do not flow back.
   For each channel of both primes the seconds, the volume pushed (the sensor's, else flow × time)
   and the mean pressure are kept.
6. Reference: 300/40/40 µL/min by flow (`--reference`) for 15 s (`--reference-s`); the reference
   pressures are the means of the last 5 s, kept with the flows and their SDs. Then every channel
   goes to zero flow until the flows settle (each under 1 µL/min for 3 s, 20 s at most): the
   pressures then are the measured rest pressures.
7. Camera check: attaching the tubing can move the chip, so the region window opens again at the
   offsets saved in phase 2, with its walls, µm/px and arrows as before; Enter or Esc accepts and
   the offsets and optics are saved again. When the region shows no walls the full-sensor window
   comes first. `--no-camera-check` skips only this check.
8. A small window on the rig shows the measured rest pressures to edit (oil, M1, M2, mbar) and
   the reference pressures; OK keeps the edited ones, Cancel the measured ones. Without a window
   they are typed in the kernel's console as `oil,M1,M2` (or sent with
   `tools/rig.py continue <job> "31,21,36"`); a bare Enter keeps the measured ones. The chip goes to those rest pressures and
   they are checked.
9. The session is kept as a row of `agent.db` in the home's control folder (its own database,
   next to `control.db`): start and end, job, state, reference flows and pressures, rest pressures
   measured and final, both primes, the camera's region and the optics after the check (those of
   phase 2 are kept in its details as `camera_first` and `optics_first`). It is also the job's
   `setup.json` and result. `tools/rig.py sessions` lists them and `status` shows the latest.

On any error or cancel the chip ends at zero flow and then at the rest pressures when they are
known, else at 0 mbar; the camera and fluidics are released, and the session is still kept, as
`failed` or `cancelled`. Only a `done` session is used by later runs: by pressure, at its
reference (`"A"`, `run-reference`) and back to its rest pressures; the flows are only read.

A job waits for the person at the rig with `wait_for_user(message)`: the message shows on the
kernel's console and as `waiting` in `status`, and the job goes on when Enter is pressed in the
console or `tools/rig.py continue <job>` is sent; cancelling the job ends the wait. With
`answer=True` it returns the line typed before Enter (or the text sent with `continue`).

### The console

The kernel's own console takes **commands** too, so the person at the rig can work without the
Mac or the network: a line typed while no job waits is a command, run with Enter (`help` lists
them; `COMMAND --help` gives a command's options, the same as `tools/rig.py`'s). The commands that
run liquid or hardware are sent as ordinary jobs, named `console-<command>`: the same queue,
liquid budget and files as a job sent from the Mac, built into the same one-line script.

```text
status                     the liquid used, the session, the job under way, the analysis queue
jobs                       the last jobs and their state
sessions [--limit N]       the session setups kept, newest first
setup [...]                as tools/rig.py setup
reference [--hold S ...]   as tools/rig.py run-reference (--no-guards too)
stepped --pressures "o,m1,m2;..." | --flows "o,m1,m2;..." [--hold S --method caps|outline --label L --no-guards]
wash [...]                 as tools/rig.py wash
view [--minutes N --method caps|outline]
cancel                     cancel the job under way
estop                      every channel to zero, the job stopped
```

While a job waits for the person at the rig, Enter (or the typed answer) answers it; only `help`,
`status`, `cancel` and `estop` run then, any other command is refused with a note. A line the
console cannot run says why in one line. The commands are there only when the kernel runs in a
terminal (its standard input a console); with `--gui control` they are typed in that terminal
while the window is open.

The kernel **logs** to `agent/agent.log` in its home (`~/.admet/agent/agent.log`; 5 MB, the last 5
kept as `agent.log.1` ... `agent.log.5`), everything from DEBUG up with its time, each HTTP
request included; the start banner names the file. Only warnings and errors also reach the
console, and only they reach a job's output, beside what its script prints.

### The liquid budget and the analysis

The **liquid budget** is the kernel's own: it counts what each flow sensor delivers and, once a
channel has given its share, zeroes every channel, stops the job and refuses any job after it
until the kernel is restarted (the budget is oil 4000, M1 700, M2 700 µL). After each job every
video the job recorded
becomes a grid of 128 of its frames (`<video>.grid.png`, 16 × 8), spaced more densely towards the
video's start and end (cosine spacing), each labelled with its frame and second and tinted green
where the live QC row nearest it (within 1 s) measured droplets (a rate above 0 from at least 30
of them) with a CV of the length under 5 %. While no job runs, the kernel then measures each such
video in full, every frame, as the analyze page does; a job that starts pauses it and it goes on
after. The console says every 10 % of it (at most every 5 s), with the chunk under way, the time
it took so far without the pauses, and a guess of the time left.

Droplet size is **L/w**: the length along the channel over the channel's width (the rig optics'
`channel_width_um`). The droplets fill the channel's width and only lengthen as they grow, so the
projected diameter hardly moves while the volume does; it is kept only as `projected_diameter_um`.
L, W and L/w come from the camera alone. The volume per droplet from the water sensors (M1 + M2
over the rate, `volume_sensor_nl`) is secondary and unverified: the sensors' zero offsets and
scales are not checked, so it can be 10–20 % off, more at low water flow. The live QC measures
L/w too (`l_over_w`, `l_over_w_half`, `cv_length_percent` in its rows) and its STABLE/UNSTABLE
state judges the CV of the length.

The analysis leaves `report2.png` (per second: the rate, L/w with its 10–90 % band and the CV of
L, each against the live QC; an L/w histogram and the steady window's summary; and the size
sequence: the droplets' size groups S/M/L found from their lengths, the order they come in, and
the alternation index, the share of droplets in an S-L pair, per second), `tracks.csv` (each
droplet's `length_um`, `width_um`, `l_over_w`), `analysis.json` (with `channel_width_um`), and,
when the job left a `steps.json`, `steps.csv`: each step from 3 s after its start, with its L, W,
L/w, CV of L, rate, phi, pressures, flows and sensor volume, the drift of its per-second L/w (%
per 10 s) and `steady` when that drift is under 1 % and the CV of L under 5 %; report2.png then
marks the steps and adds their table. These go to the run's folder and the job's, and the video
is then removed (a video whose analysis fails stays). `status` shows the
queue; `tools/rig.py fetch <job> --wait-analysis` downloads the job's files once it is done. A
video left unmeasured when the kernel stopped is measured after it starts again. The run's record,
timeline and the rest stay. A script runs as Python on the rig's computer: keep the token private
and stop the kernel when it is not in use.

## admet control

`admet serve --gui control`: the kernel with the control window on it, which drives the rig.
The window keeps the rig's settings and records every run in the admet home, `~/.admet` unless
`ADMET_HOME` or `--home` says otherwise; see [the home](../control/overview#the-home). Requires
the `control` extra.

```bash
uv run --extra control admet control
uv run --extra control admet control --home D:\admet
```

## admet analyze

`admet serve --gui analyze`: the kernel with the analyze page served over the network. It watches
the home's data folder from the start, so every run the rig recorded is listed; other folders
are added on its Files page. Requires the `analyze` extra.

| Option | Default | Meaning |
|---|---|---|
| `--host` | `0.0.0.0` | Address to listen on (every interface), for the page and the kernel's HTTP alike |
| `--port` | `8080` | The page's port (the kernel's HTTP stays on 8765) |
| `--home` | `ADMET_HOME` or `~/.admet` | The home whose data folder is watched and whose `analyze/` room keeps the registry and the results |

```bash
uv run --extra analyze admet analyze
uv run --extra analyze admet analyze --home /Volumes/data/admet --port 9000
```

## admet install-sdk

Downloads Fluigent's SDK from its official GitHub into ADMET's vendor folder.

```bash
uv run admet install-sdk                    # the release ADMET is tested with
uv run admet install-sdk --version 23.0.0   # another fgt-SDK release tag
uv run admet install-sdk --force            # replace an SDK already there
```

## Environment variables

| Variable | Meaning |
|---|---|
| `ADMET_HOME` | The admet home, instead of `~/.admet` |
| `ADMET_AGENT_TOKEN` | The token `admet serve` asks of every HTTP request, when `--token` is not given |
| `ADMET_FLUIGENT_SDK_PATH` | The Python folder of a Fluigent SDK to use (the one containing `Fluigent/SDK`); it takes precedence over the vendored copy |
