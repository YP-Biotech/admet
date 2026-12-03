"""A run's report: pressures, flows and the live QC drawn as one PNG."""

import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from admet.core.full_analysis import summarise
from admet.core.run_report import FULL_COLOUR, HEIGHT, QC_COLOUR, WIDTH, draw_analysis_report, draw_run_report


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

    def test_a_run_without_live_qc_still_has_its_report(self):
        self.assertEqual(self.draw(fluidics(5)).shape, (HEIGHT, WIDTH, 3))
        self.assertEqual(self.draw([]).shape, (HEIGHT, WIDTH, 3))


def tracks(count=1200, fps=1000.0):
    """Droplets at 120 Hz over 10 s, 40 to 42 um."""
    return [{"droplet_id": i + 1, "first_frame": int(i * fps / 120), "last_frame": int(i * fps / 120) + 5,
             "mean_diameter_um": 40.0 + i % 3} for i in range(count)]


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
                 "cv_percent": "3"} for f in range(0, 10000, 500)]
        rows += [{"kind": "fluidics", "frame": str(f), "flow_1_ul_min": "2", "flow_2_ul_min": "2"} for f in range(0, 10000, 100)]
        image = self.draw(rows)
        self.assertEqual(image.shape, (HEIGHT, WIDTH, 3))
        for colour in (FULL_COLOUR, QC_COLOUR):
            drawn = np.all(np.abs(image.astype(int) - colour) < 40, axis=2)
            self.assertGreater(int(drawn.sum()), 100)
        steady = summarise(tracks(), rows, 1000.0, 10000)["steady"]
        self.assertTrue(steady["found"])
        self.assertAlmostEqual(steady["rate_hz"], 120.0, delta=1)
        self.assertAlmostEqual(steady["volume_per_droplet_nl"], 4.0 / 60 / steady["rate_hz"] * 1000, places=3)
        self.assertEqual(steady["live_qc"]["rate_hz"], 118.0)

    def test_a_recording_without_live_qc_or_droplets_still_has_its_report(self):
        self.assertEqual(self.draw([]).shape, (HEIGHT, WIDTH, 3))
        self.assertEqual(self.draw([], found=[]).shape, (HEIGHT, WIDTH, 3))
        self.assertFalse(summarise([], [], 1000.0, 10000)["steady"]["found"])


if __name__ == "__main__":
    unittest.main()
