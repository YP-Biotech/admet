"""A file's one scale on analyze: a video's from its channel's walls, an image folder's from its images' metadata."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_scale_walls import channel


class AnalyzeScaleTests(unittest.TestCase):
    def test_a_video_has_one_scale_from_its_walls_and_the_optics_only_when_no_walls_are_found(self):
        import cv2

        from admet.ui import analyze

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v.avi"
            writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 24, (320, 60), False)
            for x in range(0, 320, 10):
                writer.write(channel(droplet_at=x))
            writer.release()
            row = SimpleNamespace(source_path=str(path), engine="opencv", settings={})
            old = {"optics": {"microns_per_pixel": 2.5, "method": "walls", "channel_width_um": 125.0}}
            with patch.object(analyze, "_video_record", return_value=old):
                scale = analyze._scale(row)
                facts = analyze._scale_facts(row)
            self.assertEqual(scale["origin"], "from the walls in the video")               # the walls, not control's 2.5
            self.assertAlmostEqual(scale["value"], 125 / 48.5, delta=0.02)
            self.assertIn("channel 125 µm", scale["how"])
            self.assertEqual([label for label, _value in facts], ["Scale"])                 # one line, no alternatives
            self.assertNotIn("Set on control", facts[0][1])
            self.assertEqual(analyze._recorded_scale(row), scale["value"])

            new = {**old, "optics_measured": {"microns_per_pixel": 2.58, "wall_px": [4.3, 52.8],
                                              "channel_width_um": 125.0}}
            with patch.object(analyze, "_video_record", return_value=new):
                scale = analyze._scale(row)
                row.settings["microns_per_pixel"] = 2.7
                facts = analyze._scale_facts(row)
            self.assertEqual((scale["value"], scale["origin"]), (2.58, "from the walls at the recording's start"))
            self.assertIn("48.50 px apart", scale["how"])
            self.assertEqual([label for label, _value in facts], ["Scale", "Typed"])        # a typed value: the only other line
            self.assertIn("2.7 µm/px, used instead", facts[1][1])

            blank = Path(tmp) / "blank.avi"
            writer = cv2.VideoWriter(str(blank), cv2.VideoWriter_fourcc(*"MJPG"), 24, (320, 60), False)
            for _ in range(10):
                writer.write(channel(droplet_at=-100) * 0 + 200)                            # no walls at all
            writer.release()
            no_walls = SimpleNamespace(source_path=str(blank), engine="opencv", settings={})
            with patch.object(analyze, "_video_record", return_value=old):
                scale = analyze._scale(no_walls)
            self.assertEqual((scale["value"], scale["origin"]), (2.5, "from the record's optics, no walls found"))
            self.assertIn("walls clicked on control, channel 125 µm", scale["how"])
            with patch.object(analyze, "_video_record", return_value=None):
                self.assertIsNone(analyze._scale(no_walls))
                self.assertIn("unknown", analyze._scale_facts(no_walls)[0][1])

    def test_an_image_folders_scale_is_the_pixel_size_its_metadata_gives(self):
        from admet.ui import analyze
        from tests.test_cellpose_helpers import ome_png

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "set1_ns.2026-12-08-18-33-43"
            folder.mkdir()
            ome_png(folder / "set1_ns_A01f00d4.PNG", pixel_size=0.88006, position=(-24954.2, -1268.0))
            row = SimpleNamespace(source_path=str(folder), engine="cellpose", settings={})

            scale = analyze._scale(row)
            facts = analyze._scale_facts(row)

            self.assertAlmostEqual(scale["value"], 0.88006)
            self.assertEqual((scale["origin"], scale["how"]), ("from the images' metadata", "OME PhysicalSizeX"))
            self.assertEqual([label for label, _value in facts], ["Scale"])
            self.assertIn("0.88006 µm/px from the images' metadata", facts[0][1])
            row.settings["px_to_um"] = 1.14
            self.assertEqual(analyze._scale_facts(row)[1], ("Typed", "1.14 µm/px, used instead"))
            bare = Path(tmp) / "bare"
            bare.mkdir()
            (bare / "a.png").write_bytes(b"not a png")
            plain = SimpleNamespace(source_path=str(bare), engine="cellpose", settings={})
            self.assertIsNone(analyze._scale(plain))
            self.assertIn("1.14 µm/px, the default", analyze._scale_facts(plain)[0][1])

    def test_the_channel_width_of_l_over_w_comes_from_the_file_then_the_recording_then_the_chip(self):
        from admet.ui import analyze

        row = SimpleNamespace(source_path="/nowhere/v.avi", settings={})
        with patch.object(analyze, "_video_record", return_value={"optics": {"channel_width_um": 100.0}}):
            self.assertEqual((analyze._recorded_channel_width(row), analyze._channel_width(row)), (100.0, 100.0))
            row.settings["channel_width_um"] = 120.0
            self.assertEqual(analyze._channel_width(row), 120.0)                   # set on the file: it wins
        with patch.object(analyze, "_video_record", return_value=None):
            self.assertEqual(analyze._channel_width(SimpleNamespace(source_path="/v.avi", settings={})), 125.0)


if __name__ == "__main__":
    unittest.main()
