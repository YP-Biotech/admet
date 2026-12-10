"""Gating: the read-time settings and the corrections, applied to the stored rows when the summary is made."""

import json
import tempfile
import unittest
from pathlib import Path

from admet.ui.analyze_gating import (
    GATING_FIELDS,
    GATING_KEYS,
    REASON_LABELS,
    gating_key,
    in_window,
    report_text,
    window_bounds,
)
from admet.ui.analyze_results import (
    StoredResult,
    file_results,
    load_stored_result,
    read_summary,
    size_histogram_chart,
    write_summary,
)

KEY = ("opencv", "/p/study/media/v.avi")


def _stored(result_dir: Path = Path("/p/results/k1")) -> StoredResult:
    return StoredResult(source_path=Path(KEY[1]), engine="opencv", sample_id="s", result_dir=result_dir,
                        metadata={"analyzed_at": "2026-12-10T10:00:00+00:00", "total_droplets": 4, "file_id": "f1",
                                  "window": "whole", "settings": {}})


def _detection(frame, droplet, x, *, length=70.0, height=58.0):
    area = length * height * 0.8
    return {"engine": "opencv", "item_id": "s", "file_id": "f1", "kind": "detection",
            "values": {"frame": frame, "droplet_id": droplet, "centroid_x": x, "centroid_y": 40.0,
                       "bbox_x": x - length / 2, "bbox_y": 11, "bbox_width": length, "bbox_height": height,
                       "equivalent_diameter": (4 * area / 3.14159) ** 0.5, "area": area,
                       "length_subpx": length, "height_subpx": height}}


def _rows():
    """A video 400 px wide with four droplets, each seen three times 20 px apart: two cross the middle, one stays
    in the left tenth (where droplets form), one in the right tenth."""
    rows = [{"engine": "opencv", "item_id": "s", "file_id": "f1", "kind": "run_context",
             "values": {"analysis": {"fps": 100.0, "microns_per_pixel": 2.0}, "frame_width": 400, "frame_height": 80}}]
    for droplet, start in enumerate((160.0, 200.0, 40.0, 350.0), start=1):
        for step in range(3):
            rows.append(_detection(droplet * 5 + step, droplet, start + 20 * step if droplet < 4 else start - 20 * step))
    return rows


def _image_rows():
    return [{"engine": "cellpose", "item_id": "imgs", "file_id": "f2", "kind": "droplet",
             "values": {"frame": frame, "droplet_id": droplet, "center_x": 10.0 * droplet, "center_y": 5.0,
                        "diameter_px": 140.0 + droplet, "area_px": 15000.0, "inclusions": frame}}
            for frame in (1, 2, 3) for droplet in (0, 1)]


class GatingTests(unittest.TestCase):
    def test_the_gating_settings_are_the_read_time_ones_per_engine(self):
        self.assertEqual(GATING_KEYS["opencv"], ("skip_left_pct", "skip_right_pct", "gate_pct", "exposure_us",
                                                 "camera_fps", "blur_share", "channel_width_um"))
        self.assertEqual(GATING_KEYS["cellpose"], ("frame_limit", "detect_inclusions", "slide_height_um"))
        self.assertNotIn("k_sigma", [name for name, *_rest in GATING_FIELDS])            # a new run: not gating
        self.assertEqual(window_bounds(400, 10, 10), (40, 360))
        self.assertEqual(window_bounds(400, 60, 60), (0, 400))                             # skips that meet: the whole width
        self.assertTrue(in_window(100, 50, 40, 360))
        self.assertFalse(in_window(10, 50, 40, 360))
        self.assertTrue(in_window(None, None, 40, 360))                                    # no box: counted
        self.assertEqual(gating_key({"read": {"gate_pct": 50, "skip_left_pct": 0.0}, "corrections": {}}),
                         gating_key({"read": {"skip_left_pct": 0, "gate_pct": 50.0}}))
        self.assertNotEqual(gating_key({"read": {"gate_pct": 50}}), gating_key({"read": {"gate_pct": 60}}))
        self.assertNotEqual(gating_key({"read": {}, "corrections": {"1:0": {"disabled": True}}}), gating_key({}))

    def test_the_window_leaves_out_the_droplets_in_the_skipped_ends_and_the_summary_says_so(self):
        whole, = file_results(_stored(), _rows())
        gated, = file_results(_stored(), _rows(), settings={KEY: {"skip_left_pct": 15.0, "skip_right_pct": 15.0}})

        self.assertEqual((whole.droplets, whole.gating_report["counted"], whole.gating_report["left_out"]["window"]), (4, 4, 0))
        self.assertEqual(gated.droplets, 2)
        self.assertEqual(gated.gating_report, {"objects": 4, "counted": 2,
                                               "left_out": {"window": 2, "frame_limit": 0, "corrections": 0},
                                               "tracked": 2, "gate_crossings": gated.gating_report["gate_crossings"]})
        self.assertEqual(gated.left_out_text, "2 outside the skip zones")
        self.assertEqual(gated.gating["read"]["skip_left_pct"], 15.0)
        self.assertEqual(gated.gating["corrections"], {})
        self.assertEqual(report_text({}), "")
        self.assertEqual(REASON_LABELS["window"], "outside the skip zones")

    def test_the_image_limit_and_the_corrections_leave_droplets_out(self):
        key = ("cellpose", "/p/study/media/imgs")
        stored = StoredResult(source_path=Path(key[1]), engine="cellpose", sample_id="imgs",
                              result_dir=Path("/p/results/k2"), metadata={"file_id": "f2"})
        two, = file_results(stored, _image_rows(), settings={key: {"frame_limit": 2}})
        fixed, = file_results(stored, _image_rows(), corrections={key: {"1:0": {"disabled": True}, "2:1": {"inclusions": 1}}})

        self.assertEqual((two.droplets, two.gating_report["left_out"]["frame_limit"]), (4, 2))
        self.assertEqual((fixed.droplets, fixed.gating_report["left_out"]["corrections"]), (5, 1))
        self.assertEqual(fixed.gating_report["objects"], 6)
        self.assertEqual(fixed.left_out_text, "1 switched off by hand")
        self.assertEqual(fixed.gating["corrections"]["2:1"], {"inclusions": 1})
        self.assertIsNone(fixed.gating_report["gate_crossings"])                           # an image has no gate

    def test_the_summary_is_kept_beside_the_rows_with_its_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_dir = Path(tmp) / "k1"
            result_dir.mkdir()
            (result_dir / "result.json").write_text(json.dumps(_stored().metadata))
            (result_dir / "rows.jsonl").write_text("\n".join(json.dumps(row) for row in _rows()) + "\n")
            stored = load_stored_result(result_dir, source_path=Path(KEY[1]), engine="opencv", sample_id="s")
            self.assertIsNone(stored.applied_gating)                                      # no summary yet
            result, = file_results(stored, _rows(), settings={KEY: {"skip_left_pct": 15.0, "gate_pct": 50.0}})

            summary = write_summary(result_dir, result)

            self.assertEqual(read_summary(result_dir)["gating"]["read"]["skip_left_pct"], 15.0)
            self.assertEqual((summary["droplets"], summary["report"]["counted"]), (3, 3))
            again = load_stored_result(result_dir, source_path=Path(KEY[1]), engine="opencv", sample_id="s")
            self.assertEqual(gating_key(again.applied_gating), gating_key({"read": {"skip_left_pct": 15.0, "gate_pct": 50.0}}))
            self.assertNotEqual(gating_key(again.applied_gating), gating_key({"read": {"skip_left_pct": 0.0}}))

    def test_the_size_histogram_is_of_the_counted_sizes(self):
        chart = size_histogram_chart([140.0] * 6 + [40.0, 300.0])
        series, = chart["series"]
        self.assertEqual(sum(series["data"]), 8)
        self.assertNotIn("markArea", series)
        self.assertEqual(size_histogram_chart([])["series"], [])


if __name__ == "__main__":
    unittest.main()
