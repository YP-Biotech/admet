# Command line

Everything starts from one command, `admet`.

```text
admet control  [--home PATH]
admet analyze  [--host HOST] [--port PORT] [--data DIR] [--home PATH]
admet rig      [--home PATH]
admet export   --tar FILE [--run RUN_ID ...] [--home PATH]
admet describe [TARGET]
admet install-sdk [--version TAG] [--force]
admet bench    [TARGET ...] [--simulated] [--model] [--minutes M] [--yes] [--home PATH]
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

## admet bench

Puts the rig through its paces and reports every check as PASS or FAIL against a stated
limit; it exits non-zero when any check fails. No droplets are needed. Targets:

| Target | What runs | What is checked |
|---|---|---|
| `camera` | the camera recording a few seconds a stage: grab alone, then to the disk, then with the preview and live QC | frames lost at each stage, time to hand over one frame, disk speed against what the camera needs |
| `fluidics` | a profile of setpoints through the protocol engine, every channel at once (`--mode pressure`, the default, needs no liquid moving; `--mode flow` needs liquid flowing) | the run ending, gaps in the telemetry, each step's length against its time stop, how fast each channel settles, accuracy and steadiness at each level |
| `sync` | camera and Fluigent together as an experiment runs them: a protocol whose every step records (`--steps`, default 3, of `--record-s`, default 20 s), pressure stepping through `--levels`, the live QC on | the run ending, telemetry gaps while recording, each step's length, the frames each recording delivered against the camera's rate, its video on the disk with every frame, live QC rows, the run sealed |
| `soak` | `sync` set after set, unattended, for `--minutes` (default 15) or `--sets N` | every `sync` check over all the sets, with the first set that failed it; the program's memory and threads from the second set to the last; the disk left |

With no target it runs them all. On real hardware it asks before driving it (`--yes`
skips the question); `--model` runs the camera in software and `--simulated` the
Fluigent, so the bench runs on any computer. The bench records in a home of its own
(under `--out` when given, so sync and soak record to that disk), with the rig's
settings copied in, so nothing lands in the real data; each set's videos are removed
once checked unless `--keep`. The report is kept in the home's `bench` folder.

```bash
uv run admet bench                                    # everything, on the rig
uv run admet bench camera --out D:/rec --seconds 60   # the camera, recording to the recording drive
uv run admet bench fluidics --levels 50,150,300 --step-s 10
uv run admet bench soak --out D:/rec                 # 15 minutes of sets on the rig, recording to D:
uv run admet bench soak --out D:/rec --sets 5 --record-s 60   # 5 sets of 3 replicates of 60 s
uv run admet bench --model --simulated --yes          # the whole bench without hardware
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
| `ADMET_FLUIGENT_SDK_PATH` | The Python folder of a Fluigent SDK to use (the one containing `Fluigent/SDK`); it takes precedence over the vendored copy |
