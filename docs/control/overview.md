# admet control

![admet control](/admet_control.png)

`admet control` is the desktop app that drives the rig. It owns the devices
directly — there is no background server — and only one instance runs per user.

```bash
uv run --extra control admet control
uv run --extra control admet control --home "D:\admet"
```

Startup never connects a device. Nothing moves until you click **Connect**.

## The workflow

The left-hand list (TOC) is the session, top to bottom:

| Stage | What you do there |
|---|---|
| **1. Setup** | Choose the acquisition mode; connect the camera and start its live preview. |
| **2. Fluigent connect** | Connect the controller (real or *Simulated Hardware*); polling starts. |
| **3. Calibration** | Set each channel's liquid, sensor table, correction and dead volume; **Apply All Corrections**. See [Calibration](./calibration). |
| **4. Priming** | Fill the lines before an experiment. |
| **5. Preflight** | Plan flow and phase ratios, the tubing map and liquid consumption. Nothing moves. |
| **6. Experiment** | Design an experiment as a table of runs, each with an id; **Run next** runs them one after another. See [Experiments](./running#experiments). |
| **7. Experiment run** | Where **Run next** plans and runs an experiment's row. |
| **8. Custom protocol** | Run any JSON protocol on its own; it takes the next id of the day's custom runs. See [Running protocols](./running). |
| **Calculations** | Calculate results from finished runs. See [Calculations](./calculations). |
| **Review runs** | Plot recorded runs: pressure, flow, droplet rate and CV. See [Review](./review). |
| **Export data** | Copy finished runs to the server folder; checked, then the videos leave this computer. See [Export](./running#export). |
| **Wash** | Flush the lines afterwards. |
| **Cleanup** | Reset safety if needed, then **Disconnect Devices**. |

Above the stage content sits the **action bar** (Plan, Execute, Confirm, Pause,
Skip, Abort); below it, the live graphs and, in camera mode, the video preview.
The camera setting **Nerd mode** draws a grid of about 256 cells on the preview,
whatever the frame size, each cell lightly tinted by its mean level from blue
(lowest) to red (highest),
and a short line under it: `320x60  Mono8  avg 80.3  grid 62-97  exp 150us
gain 0dB  76.8MB/s  focus 83%` (size, format, mean level, the levels the
colours span, exposure, gain, data rate, focus). Focus is the
sharpness of the last half second against the best seen since Nerd mode or a
camera setting last changed: turn the focus until the bar is full.
Each channel also has its own manual controls — see [Manual control](./manual).

## Acquisition mode

On **1. Setup**, choose:

- **Fluidics only** (default) — records the fluidics CSV; no camera needed.
- **Camera + fluidics** — shows the camera; protocol steps marked `"record": true`
  record video. Requires a live camera.

The mode is saved with the rig's settings and frozen into each plan, so changing
it discards unexecuted previews.

## The home

Control keeps everything in one folder, the admet home: `~/.admet`, or the
folder `ADMET_HOME` names, or the one given with `--home`. The top bar shows
which one is in use. There is nothing to create or open before a session.

```text
~/.admet/
  admet.db       one database: every run's record and timeline and the runs index,
                 the sessions, the kernel's jobs, and the rig's settings (acquisition
                 mode, each channel's calibration, the profiles and liquids you added,
                 the camera's region and µm per pixel, the preflight set-up, the
                 export folder)
  runs/<word>/   one folder per run, named by a word (otter): its recordings and,
                 once it finished, its run.db; the folder analyze watches and the
                 folders that go to the server
  jobs/<id>/     the kernel's jobs: job.json and script.py
  logs/          agent.log
  protocols/     the saved protocol definitions
  analyze/       what analyze makes
```

The rig's settings are saved as you change them and are there again at the next
start. A second rig has its own home; the runs folder is what moves between
machines, and a home whose `admet.db` is missing rebuilds its runs index from
the folders. A run's word is unique in the home and never carries the run's
name, time or session: those are in its record. Runs recorded before 0.3 keep
their long folder names as ids.
