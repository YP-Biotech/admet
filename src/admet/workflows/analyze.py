from __future__ import annotations

from .model import EditorSpec, SettingsSpec, Stage, StageAction, StageInstruction, Workflow


def create_analyze_workflow() -> Workflow:
    """Four steps: pick the runs, set how each is analysed and run, gate what is counted, view the results."""
    return Workflow(
        workflow_id="analyze",
        label="Analysis",
        stages=(
            Stage(
                "files",
                "1. Runs",
                description="The runs to analyse.",
                instruction_cards=(
                    StageInstruction("Add a folder of runs (a data or export folder), or single videos and image "
                                     "folders, to analyse.", guard="not has_matrix_rows"),
                    StageInstruction("Samples are listed under their generation condition, with their video, "
                                     "images and live QC. Tick Use on the ones to take on; put an image folder "
                                     "into its sample from the picker. Then go to 2. Analyse."),
                ),
                settings_panel=SettingsSpec("matrix", title="Runs"),
                actions=(
                    StageAction("Add folder…", "browse_folder"),
                    StageAction("Add files…", "browse_source", variant="secondary"),
                    StageAction("Clear list", "clear_matrix", guard="has_matrix_rows", variant="secondary"),
                ),
                editor=EditorSpec("file_facts"),
            ),
            Stage(
                "analyse",
                "2. Analyse",
                action="analyze",
                description="How each file is analysed: its engine's detection and measurement.",
                instruction_cards=(
                    StageInstruction("No files ticked. Tick Use on 1. Runs.", guard="not has_targets"),
                    StageInstruction("Fill in µm/px and FPS for every ticked file: the red cells are missing.",
                                     guard="not targets_ready"),
                    StageInstruction("Run analyses every red ticked file: never run, or its detection changed since; "
                                     "a green one is done. The engines detect and measure only; what is counted is "
                                     "chosen on 3. Gating. Select a file to crop it or change its detection."),
                ),
                settings_panel=SettingsSpec("matrix", title="Ticked files"),
                actions=(
                    StageAction("Run", "run", guard="targets_ready", completes=True),
                    StageAction("Stop", "stop_analysis", guard="running", variant="warning"),
                ),
                editor=EditorSpec("file_editor"),
            ),
            Stage(
                "gating",
                "3. Gating",
                description="What is counted, out of the stored rows.",
                instruction_cards=(
                    StageInstruction("Nothing analysed yet. Run the ticked files on 2. Analyse.",
                                     guard="not has_analysed"),
                    StageInstruction("Gating is applied when the stored rows are read, never by a new run: a video's "
                                     "skipped ends, gate, blur and channel width; an image folder's image limit, "
                                     "inclusions, slide height and the corrections made by hand. A yellow row's "
                                     "gating changed since its summary: Apply recomputes it from the stored rows. "
                                     "Select a sample to see what is counted."),
                ),
                settings_panel=SettingsSpec("matrix", title="Analysed samples"),
                actions=(
                    StageAction("Apply", "apply_gating", guard="has_analysed", completes=True),
                ),
                editor=EditorSpec("gating_editor"),
            ),
            Stage(
                "results",
                "4. Results",
                description="What the analysis found, as gated.",
                instruction_cards=(
                    StageInstruction("Nothing analysed yet. Run the ticked files on 2. Analyse.",
                                     guard="not has_results"),
                    StageInstruction("View only: the counted objects' numbers, as gated on 3. Gating. Export takes "
                                     "the ticked files' results."),
                ),
                settings_panel=SettingsSpec("results", title="Per file"),
                actions=(
                    StageAction("Export…", "export_csv", guard="has_results"),
                    StageAction("Export plots", "export_plots", guard="has_results", variant="secondary"),
                ),
                editor=EditorSpec("results_plots"),
            ),
        ),
    )
