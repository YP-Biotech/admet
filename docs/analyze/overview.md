# admet analyze

![admet analyze](/admet_analyze.png)

`admet analyze` serves the analysis over the network. Run it on a machine that
can see the recorded runs, the server or your own; anyone on the lab network opens
it in a browser. It reads recorded data only and never touches the rig.

```bash
uv run --extra analyze admet analyze                      # every interface, port 8080
uv run --extra analyze admet analyze --port 9000
uv run --extra analyze admet analyze --host 127.0.0.1 --home /srv/admet
```

| Option | Default | Meaning |
|---|---|---|
| `--host` | `0.0.0.0` | Address to listen on; the default is every interface |
| `--port` | `8080` | Port to listen on |
| `--home` | `ADMET_HOME` or `~/.admet` | The admet home whose `runs/` folder is watched and whose `analyze/` room holds the registry and the results |

Analyze watches the home's `runs/` folder from the start, so every run the rig
recorded is listed without a step of your own, under its word. It keeps its own room in the home:
`analyze/registry.json` lists the folders it watches and every file it knows with
its sample name, engine and settings;
`analyze/results/` holds one folder per file and detection settings, named by a
digest of the file's content and those settings, so the same video analysed the
same way is never analysed twice and a copy of the file finds its result. A video
is known by its size and its first and last megabyte; an image folder by the
names, sizes and times of its files, so listing one reads no image, and a copy
made with its times kept finds its result too.

Press **Ctrl+C** to stop. Running analyses are asked to stop cleanly first, so no
one's work is left half-written.

## The workflow

The list comes back as you left it.

| Stage | What you do there |
|---|---|
| **1. Runs** | **Add folder…** takes a folder of runs (a data folder, the export folder on the server, or one run) and lists every run's videos as samples under their generation condition; **Add files…** takes single videos and image folders. Tick **Use** on the samples to take on; put an image folder into its sample from the picker. The selected sample's first frame and facts are shown below the list. Only ticked files go on to the stages after it. |
| **2. Analyse** | How each file is analysed: fill in **µm/px** and **FPS** for every ticked file (red cells are missing; both are prefilled from the recording or the images' metadata), set a file up on its preview when it needs a crop or other detection, then **Run**. A **red** row is analysed (never run, or its detection changed since), a **green** one is done. The engines detect and measure only. **Stop** ends a run at its next step. |
| **3. Gating** | What is counted, out of the stored rows: one row per analysed sample with the settings that are applied when its rows are read, never by a new run: a video's skipped ends, gate, blur and channel width; an image folder's image limit, inclusions, slide height and the corrections made by hand. A **yellow** row's gating changed since its summary was made; **Apply** recomputes it from the stored rows; **green** is up to date. The selected sample is shown with every stored detection drawn, counted or left out. |
| **4. Results** | View only: one row per sample with the counted objects' numbers and what gating left out, the plots, and **Export…** / **Export plots**. |

Image folders are analysed with Cellpose and videos with OpenCV; both go through the
same four stages.

## Samples and files

Three words cover what is listed. A **condition** is how the droplets were made: the
protocol with the oil, cells and beads setpoints of the step that recorded, see
[Generation conditions](#generation-conditions). A **sample** is one collection: a
run's replicate, shown as `rep 1`, `rep 2`, … under its condition and numbered by
time across the runs of that condition. A **file** is a video or an image folder;
a sample holds its video, the image folders of the same droplets, and the live QC
the rig measured while the video was recorded, each a chip in its column.

A video from a run gets its condition and its sample by itself. An image folder has
no run, so it waits under **Unassigned** until you pick the sample it belongs to,
or make a sample of its own for a collection with no video. Put in the wrong one,
click its chip in the sample's row: **Move to** another sample, or **Unassign** it
back to the bottom of the list. Neither redraws the page. **Use** on a sample
ticks all its files; on a condition line, all its samples; a shift-click on a
sample ticks or clears every sample between it and the one clicked last. The
**Note** field is for anything you want to write down. Click a sample to see its
first frame below, how its droplets were made, the camera as it was set, and,
under Details, the run and step it came from. The list and every file's settings
are kept in the registry, so the screen comes back as you left it; **Rescan** at
the top lists videos that arrived in the watched folders since.

## Samples of an experiment

A run from an experiment designed in `admet control` carries its id, and each
replicate collected from it is a sample with its own id: run `K7Q-03`, its
second replicate `K7Q-03-r2`. Analyze names such a sample by its id, under the
run's condition.

Label what you collected with the sample's id: rename the folder the microscope
writes so that its name holds the id, anywhere in it, in any case, with the parts
joined by `-`, `_`, `.`, a space or nothing, the replicate as `r2` or `rep2`:
`K7Q-03-r2_set101.2026-11-26-14-03-11`, `k7q_03_rep2`. Watch the folder the
microscope writes into (**Add folder…** on 1. Runs) and every folder of
images named with an id is listed by itself and put into the sample of that id,
in the condition of its video, when the video is there. Put elsewhere or taken out
by hand, it stays where you put it. A folder with an id no run has is a sample of
its own until that run's video arrives.

Runs reach the server through its export folder, or, when the rig cannot reach
it, as a `.tar` archive of run folders (each `<run id>/` with its videos and its
`run.db`): drop the `.tar` into a watched folder and the next scan unpacks it there,
once, and lists its runs. The archive is left as it is.

## Generation conditions

A generation condition is how a file's droplets were made: the protocol and the
oil, cells and beads setpoints of the step that recorded, written
`collection o300 c40 b40`, a pressure setpoint as `o600mbar`. Every file from a
run gets it at scan, from the condition the run was planned with in `admet
control` when there is one, else from the protocol itself. Runs of one protocol at
the same setpoints thus fall into one condition on their own, whatever day they
ran. Type over a condition's line to give it an alias, `Oil 300`; the derived
condition stays beside it, and every sample of the condition takes the alias in its
name. Conditions carry through to 4. Results: the table groups its lines by
condition with the condition in a column, every file of a condition shares its hue
in the plots with a shade per file, and the export carries the condition and the
replicate of every row. A file in no condition is grouped by its sample name alone.

## Setting a video up

The preview shows the frame at its native size, scaled down to fit. **Drag on the
frame to crop**; *Full frame* clears the crop. The bar under it sets the frames
analysed (start–end, end exclusive); the slider below it picks the preview frame.
After a run, *Show the stored analysis* draws the detected droplets and their paths
over the frame.

Droplets are found as what is darker than the empty channel. The background is the
bright side of each pixel over frames sampled across the video, each frame is matched
to it in brightness (so a lamp that drifts does not matter), and a pixel counts as
droplet when it is darker than the background by a few times the camera noise, never
less than two levels. A closed rim is filled; a rim open on its bright side, as a
droplet lit from one side shows, is completed by its convex hull when that hull has
a droplet's size and shape. An opening the size of a satellite droplet keeps
satellites, wall lines and specks off the main droplets. Droplets are then followed
from frame to frame for their speed, and the generation rate is the train's speed
over the spacing between neighbouring droplets, which needs no droplet to be
followed; when too few neighbours are seen, droplets are counted as they pass a gate
line instead. When the recording's record carries the set flows, the rate cell also
shows the rate those flows must make at the measured droplet size, every flow but
the oil over the plug volume of the median droplet (see below).

### Droplet size: L/w

A video's droplet size is **L/w**: the droplet's length along the channel, L, over
the channel's width, w. The droplets of this chip fill the channel's width (about
118 µm seen in a 125 µm channel) and grow only in length, so their projected
diameter hardly moves while their volume does: between two conditions on the rig
the projected diameter changed by 1.9 % and the volume, water flow over rate, by
10.4 %. L/w follows the flows, L/w = 1 + α·φ with φ the water-to-oil flow ratio
(1.056 + 0.728·φ on the rig).

Each detection is measured to a fraction of a pixel: L is its longest line along
the flow and W its longest line across, each averaged over a few neighbouring
lines. A droplet's L and W are the medians over the frames it was followed in, the
blur streak taken off L as it is off the area, then scaled by µm/px. L/w is L over
the **channel width**, a setting of the file filled from the recording's optics
when control kept one, else 125 µm; it is applied when read, so changing it needs
no new run. The CV of the size is the CV of L (w is one number per file, so it is
also the CV of L/w).

The volume per droplet is that of a plug in the square channel: two half-sphere
caps and a body filling 0.89 of the channel's section, π/6·w³ + 0.89·w²·(L − w),
for a droplet longer than the channel is wide; a shorter one is a spheroid of its
L and W, π/6·L·W². When the recording carries its flows, the flow's own volume per
droplet, the dispersed flow over the rate, is shown beside it. The projected
diameter, that of the circle of the droplet's area, is kept as a secondary number,
labelled *projected diameter*. An image folder's droplets lie free in a slide, so
their size stays their diameter.

Two kinds of settings, on two steps. **Frame range, crop, threshold × noise,
satellite size and min droplet area** change what the pipeline finds in the
frames; change one and the video is read again: they are the settings of 2.
Analyse, with **µm/px** and **FPS**. Everything applied when the stored rows are
read, in under a second, is gating, on [3. Gating](#gating): the window and the
gate, the blur, the channel width. Tick *Show detection stages* to see each
detection step on the preview frame. *Reset settings*, by the editor's title, puts
the selected file back to the defaults and to its scale and FPS. The two editors,
a video's and an image folder's, are laid out alike: the facts first (the one
scale line, what the file holds), the engine's own settings, and the frame or
image with its detection stages.

### One scale

A file has one scale, shown on 1. Runs and in the editor with where it comes
from, and nothing else. A video's is the µm/px its channel's walls give: the walls measured when
the recording started, else the walls measured now on the video itself, with the
recording's channel width (else 125 µm) in the same line; only when no walls are
found does the scale the record carries from control stand in. An image folder's
scale is the pixel size written in its images' metadata: an EVOS or Gen5 export is
a PNG with an OME-XML chunk, and its `PhysicalSizeX` is the µm/px (the stage
positions and the field in the same chunk are kept with the analysis). The FPS of a
video is the rate the frames arrived at, from its record. A value typed over
either is the only other thing the facts show, as *Typed*, and it wins.

To set one thing on many files, type it in the column's header: every ticked file
whose engine has that setting takes it as soon as the value is entered. The
**Columns** dropdown above the table chooses which settings are shown as columns
(µm/px, FPS, the frame range and the detection settings; the frames and crop
summaries too), and the box in the **Use** header ticks or clears every file at
once. Every setting column also edits per file, in its row. A value in a header
lands, for example *Detect inclusions* off on every image folder, or
one µm/px on every video. Unticked files are left alone.

### Run and the row colours

**Run** is the one action of the stage. Every ticked row is coloured by what Run
will do to it:

- **red**: analyse. The file was never run, or a detection setting (frame range,
  crop, threshold, satellite size, min area) changed since its result was made.
- **green**: done; the result is there as set up now.

The dot in the **Status** column says the same: grey not run, blue running, amber
its detection changed since, green done. **Stop** ends a run at its next step,
and the files already finished keep their results. A freshly analysed file gets
its first summary at once, with its sample's gating as it is, so 4. Results
has it without a step of your own.

## Setting an image folder up

Image folders are grouped into frames by name (`…_z01_…a01f001d4.tif`: z-slice and
frame), min-projected over z and segmented with Cellpose. Cellpose is the slow part
and runs once per folder, at the scale in the table; inclusions are always counted
after it. Everything else about an image folder is gating (see
[3. Gating](#gating)): the image limit, whether inclusions are shown, the slide
height and the corrections made by hand. The editor shows each image with the
stored droplets drawn over it as the engine found them, a circle per droplet with
its inclusion count. Tick *Show detection stages* to see the selected image
through the pipeline, as the video editor shows a frame: the image (the
min-projection, its contrast equalised), the segmentation masks Cellpose found and
the measured objects (each outline with its equivalent diameter); the stages come
from the folder's stored run, so they appear once the folder has been run. The
folder's scale comes from its images' metadata (see [One scale](#one-scale)), and
an image folder added with **Add files…** whose name carries no sample id is a
sample of its own, named after the folder.

## Gating

The engines detect and measure once; what is counted out of the rows they stored
is chosen on **3. Gating**, by the settings that are applied when the rows are
read, so changing one never runs an engine again. Its table has one row per
analysed sample with those settings as columns, each dimmed where the sample's
engine has no such setting; a value typed in a column's header lands on every
ticked row whose engine takes it, and every column also edits per row.

For a video: **skip left / right** (% of the width left out, where droplets form
and where they leave) and the **gate** (% of the width, where droplets are counted
as they pass); the run always searches the whole width and keeps every droplet, and
the window and the gate choose among them. The **blur**: exposure, the camera's own
rate and the share of the smear the outline grew by (empty: measured on the video),
by which each droplet is shorter along the flow. The **channel width**, the w of
L/w. For an image folder: the **image limit** (a limit lower than the images
segmented counts the first ones only; a higher one segments the new images on the
next run), **detect inclusions** (whether the inclusion counts are shown), the
**slide height** (a droplet wider than the chamber it is imaged in, 130 to 160 µm
in a 100 µm slide, is flattened and its footprint reads larger than the droplet
was; with the height given, every droplet wider than it is taken as a disc of that
height with a rounded rim, and its diameter is that of the sphere of the same
volume: a 140 µm footprint in a 100 µm slide is a 130 µm droplet, 185 µm is 160
µm; 0 turns it off, and areas stay the footprints measured), and the
**corrections** made by hand on the image.

A row is **yellow** when its gating, a setting or a correction, changed since its
summary was last made, or no summary was made yet; **Apply** then makes the
summary again from the stored rows, and the row turns **green**. 4. Results and
the export read every sample with the gating of its last summary, so what they
show follows Apply; the editor below the table previews the gating as it is.

The editor is the same for both engines: the frame or image (pick it with the
slider) with every stored detection drawn, counted green and left out red (hover
one for why). A video's skipped ends are shaded and its gate line drawn; a droplet
in a skipped end is not counted. An image's droplets carry their inclusion counts
with the corrections applied, and the corrections are made here: **click** a
droplet to switch it off (or back on; a switched-off one is dashed), **shift-click**
to add an inclusion, **alt-click** to remove one; they are saved with the sample
and *Clear corrections* drops them. Beside the frame: the sample's gating settings
with the same help as always, the counts (the objects found, the counted, and what
each part of gating left out: outside the skip zones, beyond the image limit,
switched off by hand; for a video also how many of the followed droplets crossed
the gate), and a histogram of the counted objects' sizes.

## Results

The stage is one page with one table, in the Action Panel: one line per sample
under its condition's line. Each sample has a tick per source it has, **OpenCV**
for its video's analysis, **Cellpose** for its image folder's, **Live** for what
the rig measured while the video was recorded, with that source's numbers beside
the tick: droplets, **L/w** (the counted objects' median, with the mean, L, W and
w under it), the CV of L, the volume
per droplet (with the flow's under it when known), the projected diameter, the
rate and **Left out**, how many of the objects found gating left out and why
(outside the skip zones, beyond the image limit, switched off by hand), from
OpenCV; the median diameter, CV, inclusions per droplet and what was left out from
Cellpose; rate and CV from the rig, with its state in
the rig's colour. Every number is over the counted objects, as gated on 3. Gating.
A source with no number yet says why, *not run* or *stale*. A
tick off greys its numbers and takes that source out of every plot and the export;
the ticks are remembered. The table follows each tick at once; the plots are drawn
again once the ticking has rested for a moment, so ticking several samples is one
redraw. The export always takes the ticks as they are, drawn or not. Below the table come the plots, in sections that are
there when they have data:

- **Aggregated**: L/w, projected diameter, CV of size and rate as bars, one place
  per sample with a bar
  per source side by side, the video's solid, the image folder's a shade lighter,
  the rig's hatched. Samples stand in the list's order under their condition, so
  replicates sit next to each other and conditions are compared at a glance.
- **OpenCV**: the ticked videos' L/w distribution, droplets, L/w, projected
  diameter and rate over time, positions and area along the channel.
- **Cellpose**: the ticked image folders' diameter distribution and inclusions
  per droplet.
- **Live QC + Fluidics**: the four plots of the control app's Review stage,
  stacked as its *Stacked* view: every recording ticked Live, its step from its
  own start, so steps and runs overlay. Pressure and flow per channel, the
  channel told by the line pattern, then the droplet rate and CV the rig
  measured, each recording in its sample's colour.

Every sample has a colour of its own: files of one condition wear shades of the
condition's hue, one per sample, and a sample's video, image folder and live line
share its colour. Without a condition, samples whose names end in a replicate
marker (`oil_rep2`, `oil #2`) are replicates of one group and share its hue.

## The export

**Export…** asks for a folder on the server, the last one chosen proposed, and a
background process writes `analysis_<date>_<time>.tar.gz` there; the page stays
usable while it works and says when the archive is whole. The archive holds a
folder of the same name with three files, over what is ticked on 4. Results when
Export is pressed and read with the settings of the moment, so window, gate, frame
limit, slide height and hand corrections are applied:

- `droplet.csv`, one row per droplet, ready for downstream work: `sample`,
  `condition`, `replicate`, `source` (`opencv` or `cellpose`), `droplet_id`,
  `frame`, `l_over_w`, `length_um`, `width_um`, `channel_width_um`, `volume_nl`
  (the plug's), `projected_diameter_um`, `droplet_area_um2`, `pos_x_um`, `pos_y_um`,
  and `inclusions` when an exported image folder shows them. The size columns are
  empty for an image folder's droplets, whose `projected_diameter_um` is the
  droplet's diameter as imaged (unsquashed when a slide height is set). A video's droplet is one
  row with its median size and mean position over the frames it was followed in;
  an image folder's droplet is one row per droplet found in its image. The rig's
  live QC measures bursts, not droplets, so it has no rows here.
- `summary.csv`, one row per exported source of a sample, `opencv`, `cellpose` or
  `live`: droplets, L/w mean and SD, L mean, SD and CV, W mean, the channel width,
  the plug volume of the median droplet and the flow's volume per droplet for
  videos; projected diameter mean, SD and CV, area mean and SD, rate and speed;
  mean inclusions for image folders, and the rig's state for live rows; then
  `l_over_w_median`, `projected_diameter_median_um`, `left_out_count` and
  `left_out`, what gating left out in words. Every statistic is over the counted
  objects.
- `details.json`, everything else: when and with which version, each condition
  with its protocol and setpoints, and each sample with its note and its files,
  where they came from, their result key, every setting, the gating (its read
  settings and corrections) and what it left out, the scale and fps, and the live
  QC in full.

## Where results go

- `analyze/results/<key>/` in the home: one folder per file and detection settings,
  with the detections (`rows.jsonl`), the engine's summary (`result.json`) and,
  once Run or Apply made it, `summary.json`: the gating applied and what it left out.
- `analyze/registry.json`: the folders watched and the file list as left, each
  file with its settings, the gating among them.
