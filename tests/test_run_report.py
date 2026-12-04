"""A run's report: pressures, flows and the live QC drawn as one PNG."""

import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from admet.core.full_analysis import sequence_analysis, summarise, video_steps, write_steps, write_tracks
from admet.core.run_report import (ANALYSIS_HEIGHT, FULL_COLOUR, GROUP_COLOURS, HEIGHT, QC_COLOUR, WIDTH,
                                   draw_analysis_report, draw_run_report)


def fluidics(count):
    return [{"timestamp": "", "elapsed_s": str(3 + i / 10), "pressure_0_mbar": "1200", "pressure_1_mbar": str(300 + i),
             "flow_0_ul_min": str(20 + (500 if i == 7 else 0)), "flow_1_ul_min": "4", "flow_2_ul_min": "",
             "state": ""} for i in range(count)]


class RunReportTests(unittest.TestCase):
    def draw(self, rows):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = draw_run_report(rows, Path(tmp.name) / "report.png", title="20261201_120000_a")
        return cv2.imread(str(out))

    def test_pressures_flows_and_live_qc_are_drawn_on_one_png(self):
        qc = [{"elapsed_s": str(3 + i), "rate_hz": str(0 if i == 0 else 50 + i), "rate_half": "2", "diameter": "40",
               "diameter_half": "1.5", "diameter_unit": "um", "cv_percent": str(3 + i % 2), "state": "ok"}
              for i in range(12)]
        image = self.draw(fluidics(120) + qc)
        self.assertEqual(image.shape, (HEIGHT, WIDTH, 3))
        oil = np.all(np.abs(image.astype(int) - (0, 138, 208)) < 40, axis=2)
        self.assertGreater(int(oil.sum()), 100)                      # the oil channel is drawn in its colour

    def test_the_live_size_panel_shows_l_over_w_and_falls_back_to_the_diameter(self):
        from unittest import mock

        from admet.core import run_report

        def titles(rows):
            with mock.patch.object(run_report, "_panel", wraps=run_report._panel) as panel:
                self.draw(rows)
            return [call.args[3] for call in panel.call_args_list]

        sized = [{"elapsed_s": str(3 + i), "rate_hz": "50", "rate_half": "2", "l_over_w": "1.25", "l_over_w_half": "0.01",
                  "cv_length_percent": "1.5", "diameter": "40", "cv_percent": "3", "state": "ok"} for i in range(12)]
        self.assertEqual(titles(fluidics(30) + sized)[3], "live QC L/w (length over channel width)")
        older = [{k: v for k, v in row.items() if k not in ("l_over_w", "l_over_w_half", "cv_length_percent")}
                 for row in sized]
        self.assertTrue(titles(fluidics(30) + older)[3].startswith("live QC diameter"))

    def test_a_run_without_live_qc_still_has_its_report(self):
        self.assertEqual(self.draw(fluidics(5)).shape, (HEIGHT, WIDTH, 3))
        self.assertEqual(self.draw([]).shape, (HEIGHT, WIDTH, 3))


def tracks(count=1200, fps=1000.0):
    """Droplets at 120 Hz over 10 s, 40 to 42 um, 20 to 22 px long."""
    return [{"droplet_id": i + 1, "first_frame": int(i * fps / 120), "last_frame": int(i * fps / 120) + 5,
             "mean_diameter_um": 40.0 + i % 3, "length_px": 20.0 + i % 3, "height_px": 19.0} for i in range(count)]


class AnalysisReportTests(unittest.TestCase):
    def draw(self, rows, found=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = draw_analysis_report(found if found is not None else tracks(), rows, 1000.0,
                                   Path(tmp.name) / "report2.png", "20261201_120000_a", frames=10000,
                                   notes=["scale 2 um/px from optics"])
        return cv2.imread(str(out))

    def test_the_full_analysis_and_the_live_qc_are_drawn_on_one_png(self):
        rows = [{"kind": "qc", "frame": str(f), "rate_hz": "118", "diameter": "40.5", "diameter_unit": "um",
                 "cv_percent": "3", "l_over_w": "1.02", "cv_length_percent": "4"} for f in range(0, 10000, 500)]
        rows += [{"kind": "fluidics", "frame": str(f), "flow_1_ul_min": "2", "flow_2_ul_min": "2"} for f in range(0, 10000, 100)]
        image = self.draw(rows)
        self.assertEqual(image.shape, (ANALYSIS_HEIGHT, WIDTH, 3))
        for colour in (FULL_COLOUR, QC_COLOUR):
            drawn = np.all(np.abs(image.astype(int) - colour) < 40, axis=2)
            self.assertGreater(int(drawn.sum()), 100)
        steady = summarise(tracks(), rows, 1000.0, 10000)["steady"]
        self.assertTrue(steady["found"])
        self.assertAlmostEqual(steady["rate_hz"], 120.0, delta=1)
        self.assertAlmostEqual(steady["volume_sensor_nl"], 4.0 / 60 / steady["rate_hz"] * 1000, places=3)
        self.assertEqual((steady["live_qc"]["rate_hz"], steady["live_qc"]["l_over_w"]), (118.0, 1.02))

    def test_a_recording_without_live_qc_or_droplets_still_has_its_report(self):
        self.assertEqual(self.draw([]).shape, (ANALYSIS_HEIGHT, WIDTH, 3))
        self.assertEqual(self.draw([], found=[]).shape, (ANALYSIS_HEIGHT, WIDTH, 3))
        self.assertFalse(summarise([], [], 1000.0, 10000)["steady"]["found"])


def stepped_tracks(seed=3):
    """Droplets at 100 Hz for 20 s: 60 px long for the first 10 s, then lengthening 1 % a second."""
    rng = np.random.default_rng(seed)
    return [{"droplet_id": i + 1, "first_frame": 10 * i, "last_frame": 10 * i + 5, "height_px": 59.0,
             "mean_diameter_um": 130.0, "length_px": (60.0 if i < 1000 else 60.0 * (1 + 0.01 * (i - 1000) / 100))
             + rng.normal(0, 0.3)} for i in range(2000)]


def stepped_rows():
    """Fluidics rows every 100 ms: oil 10 uL/min, water 2 + 2 uL/min; the second step at higher pressure."""
    return [{"kind": "fluidics", "frame": str(f), "pressure_0_mbar": "800", "pressure_1_mbar": "400" if f < 10000 else "450",
             "pressure_2_mbar": "500", "flow_0_ul_min": "10", "flow_1_ul_min": "2", "flow_2_ul_min": "2"}
            for f in range(0, 20000, 100)]


class LOverWTests(unittest.TestCase):
    SIZES = {"microns_per_pixel": 2.0, "channel_width_um": 118.0}

    def test_the_summary_leads_with_l_over_w_the_cv_of_l_the_volume_and_phi(self):
        found = summarise(stepped_tracks()[:1000], stepped_rows(), 1000.0, 10000, **self.SIZES)
        self.assertEqual(list(found)[1:9], ["length_um", "width_um", "l_over_w", "cv_length_percent", "rate_hz",
                                            "droplets", "phi", "volume_sensor_nl"])
        self.assertAlmostEqual(found["length_um"], 120.0, delta=0.5)
        self.assertAlmostEqual(found["width_um"], 118.0, delta=0.01)
        self.assertAlmostEqual(found["l_over_w"], 120.0 / 118.0, delta=0.005)
        self.assertLess(found["cv_length_percent"], 1.0)
        self.assertAlmostEqual(found["phi"], 0.4, places=3)
        self.assertAlmostEqual(found["volume_sensor_nl"], 4.0 / 60 / 100.0 * 1000, places=3)
        self.assertEqual(found["projected_diameter_um"], 130.0)
        self.assertEqual(found["steps"], [])

    def test_each_step_is_summarised_from_3_s_in_and_a_drifting_step_is_unsteady(self):
        document = {"steps": [{"name": "a", "values": [800, 400, 500], "started_at": "2026-12-01T12:00:01.000",
                               "ended_at": "2026-12-01T12:00:11.000"},
                              {"name": "b", "values": [800, 450, 500], "started_at": "2026-12-01T12:00:11.000",
                               "ended_at": "2026-12-01T12:00:21.000"},
                              {"name": "later", "started_at": "2026-12-01T12:01:00.000",
                               "ended_at": "2026-12-01T12:01:10.000"}]}
        steps = video_steps(document, "2026-12-01T12:00:01.000", 20.0)
        self.assertEqual([(s["name"], s["start_s"], s["end_s"]) for s in steps], [("a", 0.0, 10.0), ("b", 10.0, 20.0)])
        found = summarise(stepped_tracks(), stepped_rows(), 1000.0, 20000, steps=steps, **self.SIZES)["steps"]
        steady, drifting = found
        self.assertEqual((steady["start_s"], steady["end_s"], steady["droplets"]), (3.0, 10.0, 700))
        self.assertEqual((steady["m1_mbar"], drifting["m1_mbar"], steady["phi"]), (400.0, 450.0, 0.4))
        self.assertAlmostEqual(steady["l_over_w"], 120.0 / 118.0, delta=0.005)
        self.assertLess(abs(steady["drift_percent_per_10s"]), 1.0)
        self.assertTrue(steady["steady"])
        self.assertAlmostEqual(drifting["drift_percent_per_10s"], 9.0, delta=1.5)        # 1 % a second
        self.assertFalse(drifting["steady"])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lines = write_steps(found, Path(tmp.name) / "steps.csv").read_text().splitlines()
        self.assertEqual((len(lines), lines[1].split(",")[0], lines[2].split(",")[-1]), (3, "a", "0"))
        self.assertEqual(lines[0].split(",")[1:8], ["start_s", "end_s", "length_um", "width_um", "l_over_w",
                                                    "cv_length_percent", "drift_percent_per_10s"])
        tracks_csv = write_tracks(stepped_tracks()[:3], 1000.0, Path(tmp.name) / "tracks.csv", **self.SIZES)
        row = tracks_csv.read_text().splitlines()[1].split(",")
        header = tracks_csv.read_text().splitlines()[0].split(",")
        self.assertAlmostEqual(float(row[header.index("l_over_w")]), float(row[header.index("length_um")]) / 118.0, places=3)
        self.assertEqual(row[header.index("width_um")], "118.0000")
        out = draw_analysis_report(stepped_tracks(), stepped_rows(), 1000.0, Path(tmp.name) / "report2.png", "x",
                                   frames=20000, steps=steps, **self.SIZES)
        image = cv2.imread(str(out)).astype(int)
        self.assertEqual(image.shape[1], WIDTH)
        self.assertGreater(image.shape[0], ANALYSIS_HEIGHT)                                  # the step table under it
        self.assertGreater(int(np.all(np.abs(image[ANALYSIS_HEIGHT:] - (40, 40, 200)) < 30, axis=2).sum()), 20)


LENGTHS = {"S": 58.0, "M": 62.0, "L": 67.0}


def sized(sequence, noise=0.6, seed=1):
    """Tracks at 100 Hz whose lengths follow SEQUENCE (S, M, L), height 47 px throughout."""
    rng = np.random.default_rng(seed)
    return [{"droplet_id": i + 1, "first_frame": 10 * i, "last_frame": 10 * i + 5, "height_px": 47.0,
             "length_px": LENGTHS[name] + rng.normal(0, noise), "speed_mm_s": {"S": 488, "M": 472, "L": 462}[name],
             "mean_diameter_um": 60.0} for i, name in enumerate(sequence)]


def rig_like(count=3000, seed=2):
    """Runs of M between runs of S-L pairs, as the junction switches between its two breakups."""
    rng, sequence = np.random.default_rng(seed), []
    while len(sequence) < count:
        sequence += ["M"] * int(rng.integers(2, 6)) if rng.random() < 0.5 else ["S", "L"] * int(rng.integers(1, 5))
    return sequence[:count]


def alternation(sequence):
    marks = np.zeros(len(sequence))
    for i in range(len(sequence) - 1):
        if {sequence[i], sequence[i + 1]} == {"S", "L"}:
            marks[i] = marks[i + 1] = 1
    return float(marks.mean())


class SequenceTests(unittest.TestCase):
    def test_one_size_is_one_group_and_no_alternation(self):
        found = sequence_analysis(sized(["M"] * 2000), 1000.0, 20000)
        self.assertEqual((len(found["groups"]), found["uniform"]), (1, True))
        self.assertEqual(found["groups"][0]["share"], 1.0)
        self.assertEqual(found["alternation_index"], 0.0)

    def test_strict_alternation_is_two_groups_each_followed_by_the_other(self):
        found = sequence_analysis(sized(["S", "L"] * 1000), 1000.0, 20000)
        self.assertEqual([g["name"] for g in found["groups"]], ["S", "L"])
        self.assertAlmostEqual(found["groups"][0]["length_px"], 58.0, delta=0.2)
        self.assertEqual(found["transitions"]["from_to"]["S"]["L"], 1.0)
        self.assertEqual(found["alternation_index"], 1.0)
        self.assertEqual({t["sequence"] for t in found["top_sequences"]}, {"SLSL", "LSLS"})
        self.assertTrue(all(b["index"] == 1.0 for b in found["alternation_per_second"]))

    def test_the_rig_s_mixture_is_three_groups_in_their_order(self):
        sequence = rig_like()
        found = sequence_analysis(sized(sequence), 1000.0, 10 * len(sequence), microns_per_pixel=2.0)
        self.assertEqual([g["name"] for g in found["groups"]], ["S", "M", "L"])
        self.assertEqual([g["length_px"] for g in found["groups"]], sorted(g["length_px"] for g in found["groups"]))
        self.assertAlmostEqual(found["alternation_index"], alternation(sequence), delta=0.01)
        self.assertAlmostEqual(found["transitions"]["from_to"]["S"]["L"], 1.0, delta=0.02)
        self.assertGreater(found["transitions"]["chi_square"], 100)                    # far from random order
        self.assertAlmostEqual(found["s_plus_l_over_2m"]["volume"], 1.0, delta=0.03)
        self.assertGreater(found["groups"][0]["speed_mm_s"], found["groups"][2]["speed_mm_s"])
        self.assertEqual(len(found["strip"]), 200)

    def test_the_report_shows_the_groups_their_lengths_and_the_strip(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sequence = rig_like(1500)
        out = draw_analysis_report(sized(sequence), [], 1000.0, Path(tmp.name) / "report2.png", "x",
                                   frames=10 * len(sequence))
        image = cv2.imread(str(out)).astype(int)
        self.assertEqual(image.shape, (ANALYSIS_HEIGHT, WIDTH, 3))
        for colour in GROUP_COLOURS.values():
            self.assertGreater(int(np.all(np.abs(image - colour) < 30, axis=2).sum()), 500)


if __name__ == "__main__":
    unittest.main()
