"""Filters: plain ranges on the raw detections' measured properties, applied to the stored rows at summary time."""

import json
import tempfile
import unittest
from pathlib import Path

from admet.ui.analyze_filters import (
    FILTER_DEFAULTS,
    apply_filters,
    filter_settings,
    filters_key,
    judge,
    mode_size,
    object_properties,
    report_text,
    size_window,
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
                        metadata={"analyzed_at": "2026-12-10T10:00:00+00:00", "total_droplets": 10, "file_id": "f1",
                                  "window": "whole", "settings": {}})


def _detection(frame, droplet, x, *, length=70.0, height=58.0, interior=120.0, bbox_x=None, circularity=0.9):
    """One sighting of a droplet: a plug LENGTH px long, HEIGHT px high, INTERIOR bright against a 200 background."""
    area = length * height * 0.8
    return {"engine": "opencv", "item_id": "s", "file_id": "f1", "kind": "detection",
            "values": {"frame": frame, "droplet_id": droplet, "centroid_x": x, "centroid_y": 40.0,
                       "bbox_x": x - length / 2 if bbox_x is None else bbox_x, "bbox_y": 11, "bbox_width": length,
                       "bbox_height": height, "equivalent_diameter": (4 * area / 3.14159) ** 0.5, "area": area,
                       "length_subpx": length, "height_subpx": height, "circularity": circularity, "solidity": 0.95,
                       "interior_mean": interior, "background_mean": 200.0}}


def _rows():
    """A video of ten droplets, each seen twice: six of the main size (70 px, 140 µm), two small ones (one dark,
    one bright inside), one twice as long, and one cut by the frame's left edge."""
    rows = [{"engine": "opencv", "item_id": "s", "file_id": "f1", "kind": "run_context",
             "values": {"analysis": {"fps": 100.0, "microns_per_pixel": 2.0}, "frame_width": 400, "frame_height": 80}}]
    kinds = [{}] * 6 + [{"length": 20.0, "height": 20.0, "interior": 110.0},
                        {"length": 24.0, "height": 24.0, "interior": 170.0, "circularity": 0.6},
                        {"length": 150.0}, {"bbox_x": 0.0}]
    for droplet, extra in enumerate(kinds, start=1):
        for step in range(2):
            rows.append(_detection(droplet * 4 + step, droplet, 200.0 + 10 * step, **extra))
    return rows


class JudgeTests(unittest.TestCase):
    def test_the_filters_are_plain_ranges_and_the_outcome_is_kept_or_the_filter_that_excluded(self):
        props = {"size": 140.0, "circularity": 0.9, "brightness": 0.6, "cut": False}
        self.assertIsNone(judge(props, {}))                                              # no window set: kept
        window = {"size_min": 105.0, "size_max": 175.0}
        self.assertIsNone(judge(props, window))
        self.assertEqual(judge({**props, "size": 40.0}, window), "size")
        self.assertEqual(judge({**props, "size": 300.0}, window), "size")
        self.assertEqual(judge({**props, "cut": True}, window), "cut")                   # the first filter failed
        self.assertIsNone(judge({**props, "cut": True}, {**window, "whole": False}))
        self.assertIsNone(judge({**props, "circularity": 0.5}, window))                  # off by default
        self.assertEqual(judge({**props, "circularity": 0.5}, {**window, "circularity_on": True, "circularity_min": 0.8}),
                         "circularity")
        self.assertEqual(judge({**props, "brightness": 1.5}, {**window, "brightness_on": True, "brightness_max": 1.2}),
                         "brightness")
        self.assertIsNone(judge({"size": None, "brightness": None, "cut": None}, {**window, "brightness_on": True}))   # not measured: kept
        self.assertEqual(apply_filters([props, {**props, "size": 40.0}], window), [None, "size"])

    def test_the_filter_settings_come_whole_and_typed_and_the_size_window_starts_at_the_mode(self):
        settings = filter_settings({"size_min": "100", "whole": 0, "nonsense": 1})
        self.assertEqual((settings["size_min"], settings["size_max"], settings["whole"]), (100.0, None, False))
        self.assertEqual(settings["edge_margin_px"], FILTER_DEFAULTS["edge_margin_px"])
        self.assertNotIn("nonsense", settings)
        self.assertEqual(filters_key({}), filters_key(None))
        self.assertNotEqual(filters_key({}), filters_key({"size_min": 100}))
        self.assertAlmostEqual(mode_size([70, 71, 69, 70, 70, 20, 150, 72]), 70.0, delta=0.6)
        self.assertEqual(size_window([140.0] * 6 + [40.0, 48.0, 300.0]), (105.0, 175.0))
        self.assertIsNone(size_window([]))
        cut = object_properties({"equivalent_diameter": 70.0, "bbox_x": 0, "bbox_width": 70, "bbox_y": 10,
                                 "bbox_height": 50}, scale=2.0, engine="opencv", frame=(400, 80))
        self.assertTrue(cut["cut"])
        self.assertAlmostEqual(cut["size"], 140.0)


class SummaryFilterTests(unittest.TestCase):
    """The filters run on a stored rows file when the summary is computed, never detection."""

    def test_the_summary_is_of_the_kept_objects_and_reports_what_each_filter_removed(self):
        plain, = file_results(_stored(), _rows())
        filtered, = file_results(_stored(), _rows(), filters={KEY: {"size_min": 105.0, "size_max": 175.0}})

        self.assertEqual((plain.droplets, len(plain.lengths), plain.filter_report), (10, 10, {}))   # no filters: everything
        self.assertEqual(len(plain.sizes_all), 10)
        self.assertEqual((filtered.droplets, len(filtered.lengths)), (6, 6))                          # the window only
        report = filtered.filter_report
        self.assertEqual((report["objects"], report["kept"], report["excluded"]), (10, 6, 4))
        self.assertEqual({k: v["count"] for k, v in report["removed"].items()}, {"cut": 1, "size": 3, "circularity": 0, "brightness": 0})
        self.assertGreater(report["excluded_volume_pct"], 0)
        self.assertAlmostEqual(filtered.median_l_over_w, 140 / 125)
        self.assertAlmostEqual(report["median"], 140.0)
        self.assertIn("1 cut by the edge", filtered.excluded_text)
        self.assertIn("3 outside the size window", filtered.excluded_text)
        self.assertEqual(filtered.filters["size_min"], 105.0)
        self.assertEqual(report_text({}), "")

    def test_each_filter_decides_alone_without_a_new_run(self):
        no_edge, = file_results(_stored(), _rows(), filters={KEY: {"whole": False, "size_min": 105.0, "size_max": 175.0}})
        wide, = file_results(_stored(), _rows(), filters={KEY: {"size_min": 105.0}})
        round_only, = file_results(_stored(), _rows(), filters={KEY: {"whole": False, "circularity_on": True,
                                                                     "circularity_min": 0.8}})

        self.assertEqual(no_edge.droplets, 7)                                        # the cut one is kept
        self.assertEqual(no_edge.filter_report["removed"]["cut"]["count"], 0)
        self.assertEqual((wide.droplets, max(wide.lengths)), (7, 300.0))             # no upper bound: the long one stays
        self.assertEqual(round_only.droplets, 9)                                     # only the one with circularity 0.6 goes
        self.assertEqual(round_only.filter_report["removed"]["circularity"]["count"], 1)

    def test_an_image_folders_droplets_are_filtered_by_size_edge_and_brightness(self):
        key = ("cellpose", "/p/study/media/imgs")
        stored = StoredResult(source_path=Path(key[1]), engine="cellpose", sample_id="imgs",
                              result_dir=Path("/p/results/k2"), metadata={"file_id": "f2"})

        def droplet(frame, droplet_id, diameter, x, *, interior=120.0):
            area = 3.14159 / 4 * diameter ** 2
            return {"engine": "cellpose", "item_id": "imgs", "file_id": "f2", "kind": "droplet",
                    "values": {"frame": frame, "droplet_id": droplet_id, "center_x": x, "center_y": 500.0,
                               "diameter_px": diameter, "diameter_um": diameter * 0.88, "area_px": area,
                               "inclusions": droplet_id, "bbox_x": x - diameter / 2, "bbox_y": 500 - diameter / 2,
                               "bbox_width": diameter, "bbox_height": diameter, "image_width": 1328, "image_height": 1048,
                               "circularity": 0.95, "solidity": 0.98, "interior_mean": interior, "background_mean": 180.0}}

        rows = [droplet(1, 0, 150.0, 300.0), droplet(1, 1, 152.0, 600.0), droplet(1, 2, 148.0, 900.0),
                droplet(2, 0, 151.0, 300.0), droplet(2, 1, 60.0, 600.0), droplet(2, 2, 150.0, 1270.0),
                droplet(3, 0, 70.0, 300.0, interior=175.0)]
        plain, = file_results(stored, rows, scales={key: (0.88, 0.0)})
        window = size_window(list(plain.sizes_all))
        filtered, = file_results(stored, rows, scales={key: (0.88, 0.0)},
                                 filters={key: {"size_min": window[0], "size_max": window[1]}})
        lit, = file_results(stored, rows, scales={key: (0.88, 0.0)},
                            filters={key: {"whole": False, "brightness_on": True, "brightness_max": 0.9}})

        self.assertEqual((plain.droplets, filtered.droplets), (7, 4))
        self.assertEqual({k: v["count"] for k, v in filtered.filter_report["removed"].items() if v["count"]},
                         {"size": 2, "cut": 1})
        self.assertEqual(filtered.inclusion_counts, (0, 1, 2, 0))                       # the kept droplets' only
        self.assertAlmostEqual(filtered.median_diameter, 150.5 * 0.88, places=3)
        self.assertEqual(len(filtered.droplet_rows), 4)
        self.assertEqual((lit.droplets, lit.filter_report["removed"]["brightness"]["count"]), (6, 1))

    def test_the_summary_is_kept_beside_the_rows_with_its_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_dir = Path(tmp) / "k1"
            result_dir.mkdir()
            (result_dir / "result.json").write_text(json.dumps(_stored().metadata))
            (result_dir / "rows.jsonl").write_text("\n".join(json.dumps(row) for row in _rows()) + "\n")
            stored = load_stored_result(result_dir, source_path=Path(KEY[1]), engine="opencv", sample_id="s")
            self.assertIsNone(stored.applied_filters)                                  # no summary yet
            result, = file_results(stored, _rows(), filters={KEY: {"size_min": 105.0, "size_max": 175.0}})

            summary = write_summary(result_dir, result)

            self.assertEqual(read_summary(result_dir)["filters"]["size_min"], 105.0)
            self.assertEqual((summary["droplets"], summary["report"]["kept"]), (6, 6))
            self.assertAlmostEqual(summary["median"], 140 / 125)
            again = load_stored_result(result_dir, source_path=Path(KEY[1]), engine="opencv", sample_id="s")
            self.assertEqual(filters_key(again.applied_filters), filters_key({"size_min": 105.0, "size_max": 175.0}))
            self.assertNotEqual(filters_key(again.applied_filters), filters_key({}))

    def test_the_size_histogram_shades_the_kept_window(self):
        chart = size_histogram_chart([140.0] * 6 + [40.0, 48.0, 300.0], (105.0, 175.0))
        series, = chart["series"]
        self.assertEqual(sum(series["data"]), 9)
        self.assertEqual(series["markArea"]["data"][0][0]["name"], "kept")
        self.assertNotIn("markArea", size_histogram_chart([1.0, 2.0], None)["series"][0])
        self.assertEqual(size_histogram_chart([], None)["series"], [])


if __name__ == "__main__":
    unittest.main()
