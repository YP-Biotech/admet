# Command line

Everything starts from one command, `admet`.

```text
admet control  [--home PATH]
admet analyze  [--host HOST] [--port PORT] [--data DIR] [--home PATH]
admet rig      [--home PATH]
admet export   --tar FILE [--run RUN_ID ...] [--home PATH]
admet describe [TARGET]
admet install-sdk [--version TAG] [--force]
admet agent    --token TOKEN [--port 8765] [--budget oil=4000,m1=700,m2=700] [--keep-videos]
```

## admet control

Opens the control desktop. It keeps the rig's settings and records every run in
the admet home, `~/.admet` unless `ADMET_HOME` or `--home` says otherwise; see
[the home](../control/overview#the-home). Requires the `control` extra.

```bash
uv run --extra control admet control
uv run --extra control admet control --home D:\admet
```

## admet analyze

Serves the analysis over the network. It watches the home's data folder from the
start, so every run the rig recorded is listed; `--data` adds another folder of
runs, for example the export folder on the server. Requires the `analyze` extra.

| Option | Default | Meaning |
|---|---|---|
| `--host` | `0.0.0.0` | Address to listen on (every interface) |
| `--port` | `8080` | Port |
| `--data` | none | Another folder to watch beside the home's data folder: runs, archives of runs (`.tar`), folders of images named with a sample's id |
| `--home` | `ADMET_HOME` or `~/.admet` | The home whose data folder is watched and whose `analyze/` room keeps the registry and the results |

```bash
uv run --extra analyze admet analyze
uv run --extra analyze admet analyze --home /Volumes/data/admet --port 9000
```

## admet rig

Shows the home's rig settings: where `rig.json` is and each setting it keeps.

```bash
uv run admet rig
```

## admet export

Puts finished runs into one tar archive, each run's folder as the server takes it:
its videos and its sealed `run.db`. Copy the archive to a server the rig cannot reach
and let analyze take it in. Nothing on the rig is removed; runs still going or still
encoding are left out and named.

```bash
uv run admet export --tar runs.tar
uv run admet export --tar k7q.tar --run 20261126_140000_k7q_03
```

## admet describe

Lists what the Python API offers: every operation, or one operation or engine.

```bash
uv run admet describe              # everything
uv run admet describe run_steps    # one operation: its settings and triggers
uv run admet describe acquisition  # one engine
```

## admet agent

Serves the rig on the local network, so another computer can run scripts on it and read what
they recorded. Run it instead of `admet control`: it owns the camera and the Fluigent.

```bash
uv run admet agent --token <secret>                       # every request must carry the token
uv run admet agent --token <secret> --budget oil=4000,m1=700,m2=700
```

Each job is a Python script, run one at a time with the rig's ADMET service as `service`,
a folder of its own as `out`, `check()` to stop when the job is cancelled, and `RESULT` for
what it hands back; its printed lines and log come back with it, and the script is kept with
the job under `agent/jobs/`. `tools/rig.py` sends one and follows it:

```bash
export ADMET_RIG_URL=http://<rig ip>:8765 ADMET_RIG_TOKEN=<secret>
uv run python tools/rig.py run tools/newtest.py      # output as it comes, files into rig_jobs/<id>/
uv run python tools/rig.py fetch <job> --wait-analysis   # its files once its videos are measured in full
uv run python tools/rig.py status                    # what runs, the liquid left, the analysis queue
uv run python tools/rig.py estop                     # zero every channel, stop the job
```

The rig's usual jobs are built in: a job script sees them as `rig`, so a job is one line
(`RESULT = rig.stepped(steps=[(790, 410, 520), (790, 360, 470)], hold_s=10)`), and `tools/rig.py`
has a command for each:

```bash
uv run python tools/rig.py stepped --pressures "790,410,520;790,360,470" --hold 10
uv run python tools/rig.py stepped --flows "300,40,40;300,60,60" --hold 30 --method outline
uv run python tools/rig.py wash                      # --ipa 300,80,80 --ipa-s 60 --dry 2000,2000,2000 --dry-s 120
uv run python tools/rig.py setup --minutes 3 --method caps
uv run python tools/rig.py continue <job>            # the person at the rig has done what the job waits for
```

- **stepped** connects the camera (the rig's saved settings at 320×80, live QC by `caps` or
  `outline`) and the fluidics on the rig's calibration, records one video from a second before the
  first step to a few seconds after rest, holds each step's three pressures (mbar) or flows
  (µL/min) for `--hold` s, and prints each step's mean pressures and flows over its last 5 s. It
  always ends at rest, 37/25/40 mbar oil/M1/M2, even when cancelled or failing. Each step's name,
  values, start and end go to the job's `steps.json`: `started_at`/`ended_at` on the rig
  computer's wall clock, the clock the run's timeline and the video's first frame are stamped on,
  and `start_s`/`end_s` in seconds from the recording's start.
- **wash** pauses the liquid budget, runs IPA (every channel on the IPA table) at 300/80/80 µL/min
  for 60 s, zeroes the flows and waits for the person at the rig to put each channel on an empty
  tube, dries at 2000 mbar for 120 s, then sets every channel to 0 and releases the fluidics.
- **setup** puts the chip at rest, says whether the pressures hold there, and opens a live window
  on the rig's screen for `--minutes`: the frame, the walls, what the QC method finds, droplets per
  frame and a rough rate. Esc or closing the window ends it; the last frame and 64 consecutive
  frames (`setup_burst.npy`) come back with the job.

A job waits for the person at the rig with `wait_for_user(message)`: the message shows on the
agent's console and as `waiting` in `status`, and the job goes on when Enter is pressed in the
agent's console or `tools/rig.py continue <job>` is sent; cancelling the job ends the wait.

The **liquid budget** is the agent's own: it counts what each flow sensor delivers and, once a
channel has given its share, zeroes every channel, stops the job and refuses any job after it
until the agent is restarted with a new `--budget`. After each job every video the job recorded
becomes a grid of 128 of its frames (`<video>.grid.png`, 16 × 8), spaced more densely towards the
video's start and end (cosine spacing), each labelled with its frame and second and tinted green
where the live QC row nearest it (within 1 s) had a CV of the length under 5 %. While no job runs,
the agent then measures each such video in full, every frame, as `admet analyze` does; a job that
starts pauses it and it goes on after.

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
is then removed, unless `--keep-videos` (a video whose analysis fails stays). `status` shows the
queue; `tools/rig.py fetch <job> --wait-analysis` downloads the job's files once it is done. A
video left unmeasured when the agent stopped is measured after it starts again. The run's record,
timeline and the rest stay. A script runs as Python on the
rig's computer: keep the token private and stop the agent when it is not in use.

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
| `ADMET_FLUIGENT_SDK_PATH` | The Python folder of a Fluigent SDK to use (the one containing `Fluigent/SDK`); it takes precedence over the vendored copy |
