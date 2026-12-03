"""A run's report: pressures, flows and the live QC drawn as one PNG."""

import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from admet.core.run_report import HEIGHT, WIDTH, draw_run_report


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


if __name__ == "__main__":
    unittest.main()
