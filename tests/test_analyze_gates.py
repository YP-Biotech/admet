"""Gates: rules on the stored objects' properties, applied when the summary is made, never by detection."""

import json
import tempfile
import unittest
from pathlib import Path

from admet.ui.analyze_gates import (
    DEFAULT_GATES,
    classify,
    exclude_like,
    excluded_classes,
    gates_key,
    include_like,
    mode_size,
    normalize_gates,
    object_properties,
    report_text,
    rule_from,
    rule_matches,
    rule_text,
)
from admet.ui.analyze_results import StoredResult, file_results, load_stored_result, read_summary, write_summary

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
    """A video of ten droplets, each seen twice: six of the main size, a satellite (small, dark), a bubble
    (small, bright inside), a merged one (twice as long) and one cut by the frame's left edge."""
    rows = [{"engine": "opencv", "item_id": "s", "file_id": "f1", "kind": "run_context",
             "values": {"analysis": {"fps": 100.0, "microns_per_pixel": 2.0}, "frame_width": 400, "frame_height": 80}}]
    kinds = [("main", {})] * 6 + [("satellite", {"length": 20.0, "height": 20.0, "interior": 110.0}),
                                 ("bubble", {"length": 24.0, "height": 24.0, "interior": 170.0}),
                                 ("merged", {"length": 150.0}), ("cut", {"bbox_x": 0.0})]
    for droplet, (_name, extra) in enumerate(kinds, start=1):
        for step in range(2):
            rows.append(_detection(droplet * 4 + step, droplet, 200.0 + 10 * step, **extra))
    return rows


class ClassifyTests(unittest.TestCase):
    def test_the_main_mode_is_the_densest_size_and_each_object_is_classed_against_it(self):
        self.assertAlmostEqual(mode_size([70, 71, 69, 70, 70, 20, 150, 72], 25.0), 70.0, delta=0.6)
        self.assertEqual(mode_size([], 25.0), 0.0)
        objects = [{"size": s, "brightness": b, "cut": c}
                   for s, b, c in ((140, 0.6, False), (142, 0.6, False), (144, 0.6, False), (40, 0.55, False),
                                   (48, 0.85, False), (300, 0.6, False), (141, 0.6, True), (100, 0.6, False))]

        classes = classify(objects, {})

        self.assertEqual(classes, ["main", "main", "main", "satellite", "bubble", "merged", "cut", "satellite"])
        self.assertEqual(classify(objects, {"satellite": {"pct": 40}})[-1], "off")      # below the window, not small
        self.assertEqual(classify(objects, {"mode": {"pct": 40}, "satellite": {"pct": 40}, "merged": {"pct": 40}})[-1],
                         "main")                                                          # a wider window takes it in
        self.assertEqual(excluded_classes({}), {"rule", "cut", "satellite", "bubble", "merged", "off"})
        self.assertEqual(excluded_classes({"mode": {"on": False}, "merged": {"on": False}}),
                         {"rule", "cut", "satellite", "bubble"})                           # the window off: each gate alone

    def test_gates_are_normalized_and_keyed(self):
        gates = normalize_gates({"mode": {"pct": "30"}, "nonsense": 1, "rules": [{"within": {"size": [1, 2]}}, "x"]})
        self.assertEqual(gates["mode"], {"on": True, "pct": 30.0})
        self.assertEqual(gates["whole"], DEFAULT_GATES["whole"])
        self.assertEqual(len(gates["rules"]), 1)
        self.assertNotIn("nonsense", gates)
        self.assertEqual(gates_key({}), gates_key(None))
        self.assertNotEqual(gates_key({}), gates_key({"mode": {"pct": 30}}))


class SummaryGateTests(unittest.TestCase):
    """The gates applied to a stored rows file when the summary is computed."""

    def test_the_summary_counts_the_main_mode_and_reports_what_each_gate_excluded(self):
        plain, = file_results(_stored(), _rows())
        gated, = file_results(_stored(), _rows(), gates={KEY: {}})

        self.assertEqual((plain.droplets, len(plain.lengths), plain.gate_report), (10, 10, {}))   # no gates: everything
        self.assertEqual((gated.droplets, len(gated.lengths)), (6, 6))                               # the main mode only
        self.assertEqual({k: v["count"] for k, v in gated.gate_report["classes"].items() if v["count"]},
                         {"main": 6, "satellite": 1, "bubble": 1, "merged": 1, "cut": 1})
        self.assertTrue(all(gated.gate_report["classes"][k]["excluded"] for k in ("satellite", "bubble", "merged", "cut")))
        self.assertAlmostEqual(gated.gate_report["mode"], 140.0)                                   # 70 px × 2 µm/px
        self.assertAlmostEqual(gated.median_l_over_w, 140 / 125)
        self.assertEqual(gated.gate_report["kept"], 6)
        merged = gated.gate_report["classes"]["merged"]
        self.assertGreater(merged["volume_pct"], gated.gate_report["classes"]["satellite"]["volume_pct"])
        self.assertIn("1 merged", gated.excluded_text)
        self.assertIn("1 satellites", gated.excluded_text)
        self.assertEqual(gated.gates["mode"]["pct"], 25.0)
        self.assertEqual(report_text({}), "")

    def test_each_gate_can_be_turned_off_and_the_window_gate_closes_them_all(self):
        merged_kept, = file_results(_stored(), _rows(), gates={KEY: {"mode": {"on": False}, "merged": {"on": False}}})
        window_only, = file_results(_stored(), _rows(), gates={KEY: {"satellite": {"on": False}, "merged": {"on": False},
                                                                     "bubble": {"on": False}, "whole": {"on": False}}})

        self.assertEqual(merged_kept.droplets, 7)                                   # the merged one is back
        self.assertEqual(max(merged_kept.lengths), 300.0)
        self.assertFalse(merged_kept.gate_report["classes"]["merged"]["excluded"])
        self.assertEqual(window_only.droplets, 7)                                   # the window still shuts the outliers
        self.assertTrue(window_only.gate_report["classes"]["satellite"]["excluded"])
        self.assertFalse(window_only.gate_report["classes"]["cut"]["excluded"])

    def test_a_rule_by_example_excludes_objects_like_the_one_clicked_and_include_takes_it_back(self):
        example = object_properties(_detection(0, 9, 200.0, length=150.0)["values"], scale=2.0, engine="opencv",
                                    frame=(400, 80), channel_um=125.0)
        self.assertAlmostEqual(example["size"], 300.0)
        self.assertAlmostEqual(example["brightness"], 0.6)

        gates = exclude_like({"mode": {"on": False}, "merged": {"on": False}}, example)
        rule, = gates["rules"]
        self.assertEqual(rule["within"]["size"], [255.0, 345.0])                    # ± 15 %
        self.assertEqual(rule["within"]["circularity"], [0.8, 1.0])
        self.assertTrue(rule_matches(rule, example))
        self.assertFalse(rule_matches(rule, {**example, "size": 140.0}))
        self.assertFalse(rule_matches(rule, {"size": 300.0}))                        # a property the object lacks: no match
        self.assertIn("exclude size 255–345 µm", rule_text(rule))
        self.assertEqual(exclude_like(gates, example)["rules"], [rule])             # not written twice

        ruled, = file_results(_stored(), _rows(), gates={KEY: gates})
        self.assertEqual(ruled.gate_report["classes"]["rule"]["count"], 1)
        self.assertEqual(ruled.gate_report["classes"]["merged"]["count"], 0)       # the rule comes first
        self.assertEqual(ruled.droplets, 6)
        back = include_like(gates, example)
        self.assertEqual(back["rules"], [])
        self.assertEqual(file_results(_stored(), _rows(), gates={KEY: back})[0].droplets, 7)
        self.assertEqual(rule_from({"size": None})["within"], {})

    def test_an_image_folders_droplets_are_gated_by_size_edge_and_brightness(self):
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
        gated, = file_results(stored, rows, scales={key: (0.88, 0.0)}, gates={key: {}})

        self.assertEqual((plain.droplets, gated.droplets), (7, 4))
        self.assertEqual({k: v["count"] for k, v in gated.gate_report["classes"].items() if v["count"]},
                         {"main": 4, "satellite": 1, "bubble": 1, "cut": 1})
        self.assertEqual(gated.inclusion_counts, (0, 1, 2, 0))                       # the kept droplets' only
        self.assertAlmostEqual(gated.median_diameter, 150.5 * 0.88, places=3)
        self.assertEqual(len(gated.droplet_rows), 4)

    def test_the_summary_is_kept_beside_the_rows_with_its_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_dir = Path(tmp) / "k1"
            result_dir.mkdir()
            (result_dir / "result.json").write_text(json.dumps(_stored().metadata))
            (result_dir / "rows.jsonl").write_text("\n".join(json.dumps(row) for row in _rows()) + "\n")
            stored = load_stored_result(result_dir, source_path=Path(KEY[1]), engine="opencv", sample_id="s")
            self.assertIsNone(stored.applied_gates)                                  # no summary yet
            result, = file_results(stored, _rows(), gates={KEY: {"mode": {"pct": 30}}})

            summary = write_summary(result_dir, result)

            self.assertEqual(read_summary(result_dir)["gates"]["mode"], {"on": True, "pct": 30.0})
            self.assertEqual((summary["droplets"], summary["report"]["kept"]), (6, 6))
            self.assertAlmostEqual(summary["median"], 140 / 125)
            again = load_stored_result(result_dir, source_path=Path(KEY[1]), engine="opencv", sample_id="s")
            self.assertEqual(gates_key(again.applied_gates), gates_key({"mode": {"pct": 30}}))
            self.assertNotEqual(gates_key(again.applied_gates), gates_key({}))


if __name__ == "__main__":
    unittest.main()
