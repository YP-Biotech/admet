# Command line

Everything starts from one command, `admet`. It runs one program, the kernel, puts a
window on it when asked, and sends the kernel's commands to it as one shots.

```text
admet serve [--gui control|analyze] [--home PATH] [--host HOST] [--port 8765] [--token TOKEN]
            [--simulated] [--temp] [--analyze-port 8080]
admet control  [--home PATH]                                  = admet serve --gui control
admet analyze  [--host HOST] [--port 8080] [--home PATH]      = admet serve --gui analyze
admet exec <command> [options] [--rig URL] [--token TOKEN]    one shot on a kernel: see below
admet install-sdk [--version TAG] [--force]
```

The commands of 0.2 that are gone: `agent` (it is `serve`), `describe`, `rig`,
`export` and `export-run`; `tools/rig.py` is gone too, its commands are `admet exec <command>`
(`run-reference` is `reference`).

## admet serve

Runs the kernel: a console on its own terminal, HTTP for other computers on the local
network, one queue of jobs, and the full analysis of what the jobs record while no job
runs. With a camera or Fluigent instruments it can open, or with `--simulated`, the
rig's commands are available; without them the commands that need the rig are refused
and the analysis works. Nothing is probed in a way that holds a device. The start banner says
plainly what this kernel is, one line each: `serves` (`rig: 1 Basler camera(s), 3
Fluigent instrument(s)`, `rig, SIMULATED`, or `analysis only (no instruments)`), `home`
(the folder, and `temporary` with `--temp`), `http` (the address, and the token when one
was made for this start), `gui` (the window attached, or none), `log` and `budget` (the
limits and where they came from: `from session 4` or `from default`).

```bash
uv run admet serve --token <secret>                       # every request must carry the token
uv run admet serve --token <secret> --simulated --temp    # no hardware, nothing kept: a test on any computer
uv run --extra control admet serve --gui control          # the control window beside it
uv run --extra analyze admet serve --gui analyze          # the analyze page beside it
```

| Option | Default | Meaning |
|---|---|---|
| `--gui` | none | A window on this kernel: `control`, the Qt control window, or `analyze`, the analyze page |
| `--home` | `ADMET_HOME` or `~/.admet` | The folder the kernel works in: `admet.db`, `runs/`, `jobs/`, `logs/`; see [the home](../control/overview#the-home) |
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

During generation the rig automatically opens a desktop window showing the run word, camera frame, frame and QC age, generation rate (Hz), CV of droplet length (%) and L/w. Its timeline uses the renderer that writes `report.png`. The window stays open during a guard pause and closes when generation ends. Closing it yourself leaves the run in progress. For remote viewing, open `http://<rig>:8765/live` and enter the kernel token. Liquid counters in `status` track consumption against the session setup.

`--simulated` runs every job on a simulated camera and simulated Fluigent instruments, without
touching any hardware: the built-in commands need no `simulated=True`. The camera gives Mono8 frames
of an empty straight channel (two dark walls 50 px apart, centred in the 320×80 region at offset
(0, 0) of a 640×480 sensor) at 3640 frames a second (fewer on a taller region), so live view,
recordings, frame grids and the full analysis run as on the rig; a wash keeps the simulated M units on
water, as they have no IPA table. `--temp` gives the kernel a fresh temporary home (`admet-temp-…` in
the system's temporary folder), deleted when it stops (Ctrl+C, a kill, a crash as far as
possible): runs, videos, `admet.db`, the jobs and `agent.log` go with it. It does not go with
`--home`. With both, the temporary rig settings start with the camera at 320×80, offsets (0, 0),
and the optics of a 125 µm channel at 2.5 µm/px, so the camera steps work at once. The start
banner says SIMULATED and names the temporary home.

## admet exec: one shots on a kernel

Every command of the kernel is a subcommand of `admet exec`; `admet exec --help` lists
them, the ones that need the rig marked. With `--rig URL` (or `ADMET_RIG_URL` and
`ADMET_RIG_TOKEN` in the environment) it goes to that kernel over HTTP: a job is
submitted, its output streamed as it comes, and its files fetched when it ends; a service
command prints its answer. Without `--rig`, a kernel is started in this process for the
call, on `--home`: the service commands print the local state, the rig's commands need
instruments or `--simulated`.

```bash
export ADMET_RIG_URL=http://<rig ip>:8765 ADMET_RIG_TOKEN=<secret>
uv run admet exec setup --budget 5000,1000,1000   # the session: camera, priming, reference, rest, liquid
uv run admet exec stepped --pressures "790,410,520;790,360,470" --hold 10
uv run admet exec stepped --flows "300,40,40;300,60,60" --hold 30 --method outline --collect 2
uv run admet exec stepped --pressures "790,410,520" --no-guards --keep-video
uv run admet exec reference --hold 30               # the session's reference pressures, recorded
uv run admet exec wash                              # --ipa 300,80,80 --ipa-s 60 --dry 2000,2000,2000 --dry-s 120
uv run admet exec view --minutes 3 --method caps
uv run admet exec run tools/newtest.py              # a script: output as it comes, files into the receiving home
uv run admet exec fetch <job> --wait-analysis       # its files once its videos are measured in full
uv run admet exec status                            # the liquid left, the session, what runs, the analysis queue
uv run admet exec sessions --limit 5                # the session setups kept on the rig, newest first
uv run admet exec continue <job>                    # the person at the rig has done what the job waits for
uv run admet exec continue <job> "31,21,36"         # ... with what they would type at the rig
uv run admet exec cancel <job>                      # or admet exec estop: every channel to zero, the job stopped
uv run admet exec status --home ~/.admet            # no --rig: a kernel in this process, the local state
uv run admet exec stepped --flows "300,40,40" --hold 5 --simulated   # a simulated kernel in this process
```

Every one shot takes `--rig URL` and `--token TOKEN` (defaults from the environment), and `--home PATH`
for a kernel in this process. A job command also takes `--name NAME` (the job's name), `--out DIR` (the
ADMET home on this computer the delivery goes into, `rig_jobs` by default: `jobs/<id>/`, `runs/<word>/`,
`analyze/`), `--wait-analysis` and `--videos`.

The one shot follows the job's output and returns when the job ends, at rest. Its delivery (the job's
files, its runs' files, the measurements and reports) comes at once when the rig has already measured the
recordings, else with `--wait-analysis`, or later with `admet exec fetch JOB`: the rig measures while idle.
The videos stay on the rig; `--videos` puts them in the delivery too. The delivery keeps the rig's
identifiers, paths and metadata; a failed measurement comes with its error.

### The commands

The commands are one registry (`admet.kernel.commands`): one typed function each, and from
its signature the console's and the command line's parsers, `GET /commands` and the job come.
A command that needs the rig is refused on an analysis-only kernel, with the reason. Three
values are written `oil,m1,m2` (`300,80,80`), steps `"o,m1,m2;o,m1,m2"`, a list of steps
`2,3` or `2-3`; a `--flag` with a `--no-flag` is on or off.

#### stepped

Steps of three pressures or flows, one recording, back to rest. Needs the rig. One of
`--pressures`, `--flows` is required.

| Option | Default | Meaning |
|---|---|---|
| `--pressures` | none | mbar per step, oil,m1,m2: `"790,410,520;790,360,470"` |
| `--flows` | none | µL/min per step, oil,m1,m2: `"300,40,40;300,60,60"` |
| `--hold` | `10` | s each step is held |
| `--method` | `caps` | live QC method: `caps` or `outline` |
| `--label` | `stepped` | the recording's label |
| `--record` / `--no-record` | on | the camera and a recording |
| `--guards` / `--no-guards` | on | the run guards: the drift check (by pressure), the camera, frame rate, QC and fluidics checks |
| `--collect` | none | the steps whose droplets go to the CLEAN vessel, 1-based (`2,3` or `2-3`); the rest is WASTE |
| `--keep-video` / `--no-keep-video` | retained | compatibility flag |

#### reference

The session's reference pressures held and recorded, back to rest (a stepped run of one
step, `"A"`). Needs the rig.

| Option | Default | Meaning |
|---|---|---|
| `--hold` | `30` | s the reference is held |
| `--method` | `caps` | live QC method: `caps` or `outline` |
| `--label` | `reference` | the recording's label |
| `--record` / `--no-record` | on | the camera and a recording |
| `--guards` / `--no-guards` | on | the run guards |
| `--keep-video` / `--no-keep-video` | retained | compatibility flag |

#### wash

IPA, wait for empty tubes, air to dry, then every channel at 0. Needs the rig.

| Option | Default | Meaning |
|---|---|---|
| `--ipa` | `300,80,80` | IPA flows, µL/min, oil,m1,m2 |
| `--ipa-s` | `60` | s of IPA |
| `--dry` | `2000,2000,2000` | drying pressures, mbar |
| `--dry-s` | `120` | s of drying |

#### setup

The session: camera, priming, reference and rest pressures, the liquid budget. Needs the rig.

| Option | Default | Meaning |
|---|---|---|
| `--prime` | `100,50,50` | priming flows, µL/min, oil,m1,m2 |
| `--reference` | `300,40,40` | reference flows, µL/min |
| `--reference-s` | `15` | s the reference flows are held |
| `--position-min` | `10` | min the full-sensor window stays |
| `--roi-min` | `10` | min the region window stays |
| `--prime-timeout-min` | `10` | min each priming wait lasts |
| `--camera` / `--no-camera` | on | the camera position and its check |
| `--camera-check` / `--no-camera-check` | on | the camera check after the reference |
| `--budget` | the kernel's limits | the liquid in the reservoirs, µL, oil,m1,m2; prefilled in the setup's window, edited there |

#### view

The chip at rest and a live window on the rig's screen. Needs the rig.

| Option | Default | Meaning |
|---|---|---|
| `--minutes` | `3` | min the window stays |
| `--method` | `caps` | live QC method: `caps` or `outline` |

#### run SCRIPT

A Python script run as a job, with `service`, `out`, `check`, `wait_for_user`, `rig` and
`command` in hand (see [Jobs](#jobs)). `SCRIPT` is the file's path; its text is the job.

| Option | Default | Meaning |
|---|---|---|
| `--keep-video` / `--no-keep-video` | retained | compatibility flag |

#### status, jobs, sessions, cancel, estop, continue

The service commands run at once on the kernel, not as jobs, and print their lines:

| Command | Meaning |
|---|---|
| `status` | the liquid used and where the budget came from, the session, the job under way, the analysis queue |
| `jobs [--limit 10]` | the last jobs and their state, with the run each recorded; the jobs of earlier kernels too |
| `sessions [--limit 10]` | the session setups kept, newest first, each with its budget |
| `cancel [JOB]` | cancel a job: the one given, else the one under way; a running one ends the way its command ends, the chip at the session's rest |
| `estop` | every channel to zero, the job stopped |
| `continue JOB [TEXT]` | the person at the rig has done what the job waits for, with what they would type |

For an unattended agent, run `admet serve` on the receiving computer. Set `ADMET_RETURN_TOKEN` to that receiver’s token and submit with `--rig URL --return-to http://<receiver>:8765`. The command returns the job ID immediately. The rig pushes the completed archive and retries across disconnects and kernel restarts until the receiver acknowledges that ID. An HTTP submitter can supply `"return_to": {"url": "http://<receiver>:8765", "token": "<receiver token>"}` in its submission.

#### fetch

`admet exec fetch JOB [--videos]` waits until the job's recordings are measured, then receives its
delivery into `--out`. Over HTTP, `GET /jobs/<id>/delivery[?videos=1]` is the same: 202 while the job or
its measurement is under way, 200 with the zip archive and its receipt.

### Jobs

Each job is a Python script, run one at a time with the rig's ADMET service as `service`,
a folder of its own as `out`, `check()` to stop when the job is cancelled, `budget`,
`wait_for_user(message)`, the built-in rig commands as `rig` and the registry as
`command(name, **args)`; `RESULT` is what it hands back. Its printed lines and the warnings of
its log come back with it, and the script is kept with the job under `jobs/<id>/` (`job.json`
and `script.py`, nothing else), the job indexed in `admet.db` so it is listed after a restart
too. A command sent by name is the one-line script `RESULT = command("stepped", pressures=[(790.0,
410.0, 520.0)], hold=10.0)`; a script of your own, sent with `run`, may call the same
(`command("wash")`) or the rig commands directly:

```python
RESULT = rig.stepped(steps=[(790, 410, 520), (790, 360, 470)], hold_s=10)
```

Every dispatched job receives a keyword run before its first action. Additional independent protocol runs launched by a script carry the same job ID. The sender and the rig use the following layout.

| Path | Contents |
|---|---|
| `admet.db` | Sessions, rig settings, run records, job ownership and the `analysis_results` index |
| `jobs/<job-id>/` | Submitted script, job state, owned run words and per-video analysis status. The sender also stores `delivery.json` here. |
| `runs/<word>/` | Sealed `run.db`, original recordings and tags, step times, sensor timeline and live QC report |
| `analyze/results/<result-id>/` | Unified `rows.jsonl`, versioned `result.json` with processing settings, source, field names by row kind, and contour files when available |
| `analyze/reports/<word>/<recording-stem>/` | Derived tracks, step summaries and full-analysis report |

Each line of `rows.jsonl` has a `kind` and a `values` object. Use the Analyze Gating stage to change the counting gate, frame selection, inclusive ranges on numeric measurements, and object corrections, then group results by condition. For custom filters, read the original rows and select any measured field. The SQLite index links each result ID to its source recording, run word, engine, schema version, processing settings and result directory.

Over HTTP (every request with `Authorization: Bearer <token>`): `GET /commands` lists the
commands with their parameters, help, `needs` and whether this kernel can run them;
`POST /jobs` with `{"command": "stepped", "args": {"pressures": [[790, 410, 520]], "hold": 10},
"name": "dose"}` submits a command as a job (its arguments validated, `400` says what is wrong)
and with `{"script": "...", "name": "...", "keep_video": false}` a script; `GET /jobs/<id>`
(`?since=N` for the output after line N; `files` lists the job's own files and its run's, `runs`
the run's word), `GET /jobs/<id>/files/<name>` (a file of either), `POST /jobs/<id>/cancel`,
`POST /jobs/<id>/continue` (`{"text": "..."}`), `POST /commands/<name>` (`{"args": {...}}`) runs
a service command at once, `GET /status`, `GET /sessions?limit=N`, `POST /estop`,
`GET /runs` (the run folders), `GET /runs/<word>` (a run's files) and `GET /runs/<word>/<name>`
(one of them, the videos included).

- **stepped** connects the camera (the rig's saved settings and offsets at 320×80, live QC by
  `caps` or `outline`) and the fluidics on the rig's calibration, records one video from a second
  before the first step to a few seconds after rest, holds each step's three pressures (mbar) or
  flows (µL/min) for `--hold` s, and prints each step's mean pressures and flows over its last 5 s.
  It always ends at rest, even when cancelled or failing: the latest session's rest pressures, or
  37/25/40 mbar oil/M1/M2 when the rig has no session. In a job a step may be `"A"`, the latest
  session's reference pressures (`rig.stepped(steps=["A", (790, 410, 520)])`). Each step's name,
  values, start and end go to the run's `steps.json`: `started_at`/`ended_at` on the rig computer's wall clock, the clock the run's
  timeline and the video's first frame are stamped on, and `start_s`/`end_s` in seconds from the
  recording's start.
- **collecting** (`--collect 2,3`) marks which steps use the CLEAN vessel. The console announces vessel changes. A guard pause sends the outlet back to WASTE.

- **wash** pauses the liquid budget, runs IPA (every channel on the IPA table) at 300/80/80 µL/min
  for 60 s, zeroes the flows and waits for the person at the rig to put each channel on an empty
  tube, dries at 2000 mbar for 120 s, then sets every channel to 0 and releases the fluidics.
- **view** puts the chip at rest, says whether the pressures hold there, and opens a live window
  on the rig's screen for `--minutes`: the frame, the walls, what the QC method finds, droplets per
  frame and a rough rate. Esc or closing the window ends it; the last frame and 64 consecutive
  frames (`view_burst.npy`) come back with the job.
- **reference** (`rig.reference(hold_s=30)` in a job) is a stepped run of one step, the
  latest session's reference pressures, held for `--hold` s and recorded, then back to its rest.
- **Raw recordings** stay with their run for remeasurement. The legacy `--keep-video` flag is accepted.

### Run guards

| Guard | Trips when | On by default |
|---|---|---|
| `drift` | a channel's A-now / A-session ratio is more than 10 % from 1 (the drift check before the steps of a pressure run) | yes |
| `walls` | either channel wall, found on the live frames, sits more than 8 px from where the run first saw it, for 3 s | no: `guards={"walls": 8}` in a job |

A trip rests the chip, keeps what was recorded and says why; the job waits for Enter at the rig (or
`admet exec continue JOB`) for 10 min, then goes on alone, and ends at rest: nothing is replayed, the
next generation is a new job. `--no-guards` turns both off; a dict in a job sets limits by name
(`guards={"drift": 5, "walls": 12}`), `False` drops one. The rig's live window is what watches the
camera during a run.

### Session setup

**setup** (`rig.session_setup(...)`) is the session setup, done with the person at the rig. Each
phase is announced on the kernel's console; each wait is Enter there (or
`admet exec continue <job>`), and each window ends with Esc or by closing it:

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
8. A small window on the rig shows the measured rest pressures to edit (oil, M1, M2, mbar), the
   reference pressures, and three fields "liquid in the reservoirs, µL" prefilled with `--budget`
   when given, else the kernel's current limits; OK keeps the edited ones, Cancel the measured
   rest and the liquid as shown. Without a window they are typed in the kernel's console, the rest
   as `oil,M1,M2` in mbar, then the liquid in µL (or sent with `admet exec continue <job> "31,21,36"`);
   a bare Enter keeps the measured ones, or the prefilled liquid. The chip goes to those rest
   pressures and they are checked.
9. The session is kept as a row of the home's `admet.db` under a word of its own (`aardvark`;
   the sessions' words come from another list than the runs', so the two never look alike):
   start and end, job, state, reference flows and pressures, rest pressures measured and final,
   both primes, the camera's region and the optics after the check (those of phase 2 are kept in
   its details as `camera_first` and `optics_first`), and the liquid as `budget` in its details.
   It is also the job's `setup.json` and result. The kernel's liquid budget is then reset to the
   liquid, its counters started over. `admet exec sessions` lists the sessions and `status` shows
   the latest; every run recorded from then on carries the session's word in its record.

On any error or cancel the chip ends at zero flow and then at the rest pressures when they are
known, else at 0 mbar; the camera and fluidics are released, and the session is still kept, as
`failed` or `cancelled`. Only a `done` session is used by later runs: by pressure, at its
reference (`"A"`, `reference`) and back to its rest pressures; the flows are only read.

A job waits for the person at the rig with `wait_for_user(message)`: the message shows on the
kernel's console and as `waiting` in `status`, and the job goes on when Enter is pressed in the
console or `admet exec continue <job>` is sent; cancelling the job ends the wait. With
`answer=True` it returns the line typed before Enter (or the text sent with `continue`).

### The console

The kernel's own console takes **commands** too, so the person at the rig can work without the
Mac or the network: a line typed while no job waits is a command, run with Enter (`help` lists
them from the registry, with the ones this kernel cannot run marked; `COMMAND --help` gives a
command's options, the same as `admet exec COMMAND --help`). The commands that run liquid or hardware
are sent as ordinary jobs, named `console-<command>`: the same queue, liquid budget and files as
a job sent from another computer, the same one-line script. The service commands run at once.

```text
status                     the liquid used, the session, the job under way, the analysis queue
jobs [--limit N]           the last jobs and their state, with the run each recorded
sessions [--limit N]       the session setups kept, newest first
setup [...]                as admet exec setup
reference [--hold S ...]   as admet exec reference (--no-guards, --keep-video too)
stepped --pressures "o,m1,m2;..." | --flows "o,m1,m2;..." [--hold S --method caps|outline --label L --collect 2,3 --no-guards]
wash [...]                 as admet exec wash
view [--minutes N --method caps|outline]
run SCRIPT                 a script on the rig computer, as a job
cancel [JOB]               cancel the job under way, or JOB
estop                      every channel to zero, the job stopped
continue JOB [TEXT]        answer a waiting job
```

While a job waits for the person at the rig, Enter (or the typed answer) answers it; only `help`,
`status`, `cancel`, `estop` and `continue` run then, any other command is refused with a note. A line the
console cannot run says why in one line. The commands are there only when the kernel runs in a
terminal (its standard input a console); with `--gui control` they are typed in that terminal
while the window is open.

The kernel **logs** to `logs/agent.log` in its home (`~/.admet/logs/agent.log`; 5 MB, the last 5
kept as `agent.log.1` ... `agent.log.5`), everything from DEBUG up with its time, each HTTP
request included; the start banner names the file. Only warnings and errors also reach the
console, and only they reach a job's output, beside what its script prints.

### The liquid budget and the analysis

Liquid counters integrate the flow sensors. Setup records the starting amounts in the session. Live generation takes priority over the offline measurement worker. If the kernel exits during measurement it measures the unfinished recording on restart and reuses completed results.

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
marks the steps and adds their table. These reports live under `analyze/reports/<word>/<recording-stem>/`. The submitting CLI receives the measurements and reports as soon as the job's analysis finishes.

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
the home's `runs/` folder from the start, so every run the rig recorded is listed under its word;
other folders are added on its Files page. Requires the `analyze` extra.

| Option | Default | Meaning |
|---|---|---|
| `--host` | `0.0.0.0` | Address to listen on (every interface), for the page and the kernel's HTTP alike |
| `--port` | `8080` | The page's port (the kernel's HTTP stays on 8765) |
| `--home` | `ADMET_HOME` or `~/.admet` | The home whose `runs/` folder is watched and whose `analyze/` room keeps the registry and the results |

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
| `ADMET_RIG_URL` | The kernel a one shot (`admet exec <command>`) goes to, when `--rig` is not given |
| `ADMET_RIG_TOKEN` | Its token, when `--token` is not given |
| `ADMET_FLUIGENT_SDK_PATH` | The Python folder of a Fluigent SDK to use (the one containing `Fluigent/SDK`); it takes precedence over the vendored copy |
