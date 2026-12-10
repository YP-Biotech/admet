import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import numpy as np

from admet.core.run import JsonlRunSink, RunJob
from admet.engines.cellpose.cache import Cache
from admet.engines.cellpose.config import load_config
from admet.engines.cellpose.correction import update_results_with_inclusions
from admet.engines.cellpose.detection import CellposeDetection, CellposeUnavailableError, _coordinate_values
from admet.engines.cellpose.engine import create_engine, image_positions
from admet.engines.cellpose.metadata import folder_metadata, pixel_size_um, png_text, read_ome
from admet.engines.cellpose.scanprotocol import build_layout, field_cells
from admet.engines.cellpose.settings import CELLPOSE_SETTINGS

OME_XML = """<?xml version='1.0' encoding='UTF-8'?><OME xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <Plate ID="p" Name="Slide - Facing Up"><Well ID="Well:A01" Row="1" Column="1">
    <WellSample ID="field" Index="{field}" /><ImageRef ID="Image:" /></Well></Plate>
  <Image ID="Image:" Name="Trans"><CreationDate>2026-12-08T18:34:26Z</CreationDate>
    <Pixels ID="Pixels:" SizeX="1328" SizeY="1048" SizeZ="1" SizeC="1" SizeT="1" PhysicalSizeX="{size}"
            PhysicalSizeY="{size}" Type="uint16">
      <Plane TheZ="0" TheC="4" TheT="0" ExposureTime="0.0035" PositionX="{x}" PositionY="{y}" PositionZ="-415.5" />
    </Pixels></Image></OME>"""


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def ome_png(path: Path, *, pixel_size: float = 0.88, position=(0.0, 0.0), field: int = 0, text: str | None = None,
            kind: bytes = b"tEXt") -> Path:
    """A one-pixel grey PNG with an OME-XML text chunk, as an EVOS or Gen5 export carries it."""
    xml = OME_XML.format(size=pixel_size, x=position[0], y=position[1], field=field) if text is None else text
    body = b"OME\0" + (xml.encode("latin-1") if kind == b"tEXt" else
                       b"\0" + zlib.compress(xml.encode("latin-1")) if kind == b"zTXt" else
                       b"\0\0\0\0" + xml.encode("utf-8"))
    data = (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + _chunk(kind, body) + _chunk(b"IDAT", zlib.compress(b"\0\0")) + _chunk(b"IEND", b""))
    Path(path).write_bytes(data)
    return Path(path)


class OmeMetadataTests(unittest.TestCase):
    """The pixel size, stage position and field an export's images carry in their OME-XML chunk."""

    def test_the_ome_chunk_is_read_from_a_png_in_any_of_its_text_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            for kind in (b"tEXt", b"zTXt", b"iTXt"):
                path = ome_png(Path(tmp) / f"{kind.decode()}.png", pixel_size=0.8800603, position=(-24954.2, -1268.03),
                               field=3, kind=kind)
                found = read_ome(path)
                self.assertAlmostEqual(found["pixel_size_um"], 0.8800603, msg=kind)
                self.assertEqual(found["size"], [1328, 1048])
                self.assertEqual(found["position_um"], [-24954.2, -1268.03, -415.5])
                self.assertEqual((found["field"], found["well"], found["taken_at"]), (3, "A01", "2026-12-08T18:34:26Z"))
                self.assertAlmostEqual(found["exposure_s"], 0.0035)
            self.assertIn("PhysicalSizeX", png_text(path))
            (Path(tmp) / "plain.png").write_bytes(b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", bytes(13)) + _chunk(b"IEND", b""))
            self.assertIsNone(read_ome(Path(tmp) / "plain.png"))                          # a PNG without the chunk
            (Path(tmp) / "not.png").write_bytes(b"II*\x00")
            self.assertIsNone(read_ome(Path(tmp) / "not.png"))                            # not a PNG at all
            self.assertIsNone(read_ome(ome_png(Path(tmp) / "broken.png", text="<OME><Pixels")))   # unreadable XML

    def test_a_folders_pixel_size_is_the_one_its_images_agree_on_and_the_positions_are_kept_per_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "set1_ns.2026-12-08-18-33-43"
            folder.mkdir()
            ome_png(folder / "set1_ns_Bottom Slide_R_p00_0_A01f00d4.PNG", pixel_size=0.88, position=(100.0, 200.0), field=0)
            ome_png(folder / "set1_ns_Bottom Slide_R_p00_0_A01f01d4.PNG", pixel_size=0.88, position=(1400.0, 200.0), field=1)
            (folder / "notes.txt").write_text("x")

            metadata = folder_metadata(folder)
            positions = image_positions(metadata)

            self.assertEqual(metadata["pixel_size_um"], 0.88)
            self.assertEqual(pixel_size_um(folder), 0.88)
            self.assertEqual(sorted(metadata["images"]), ["set1_ns_Bottom Slide_R_p00_0_A01f00d4.PNG",
                                                          "set1_ns_Bottom Slide_R_p00_0_A01f01d4.PNG"])
            self.assertEqual(positions["pixel_size_um"], 0.88)
            self.assertEqual(positions["positions"]["1"], {"position_um": [1400.0, 200.0, -415.5], "field": 1})
            self.assertIsNone(pixel_size_um(Path(tmp)))                                    # no image with metadata
            self.assertEqual(folder_metadata(Path(tmp) / "gone"), {})

    def test_the_engines_scale_comes_from_the_metadata_unless_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "imgs"
            folder.mkdir()
            ome_png(folder / "a01f00d4.png", pixel_size=0.88, position=(1.0, 2.0))
            engine = create_engine(CELLPOSE_SETTINGS)

            from_metadata = engine._config_from_settings({"px_to_um": None}, folder)
            typed = engine._config_from_settings({"px_to_um": 1.5}, folder)
            default = engine._config_from_settings({"px_to_um": None}, Path(tmp))

            self.assertEqual((from_metadata["px_to_um"], typed["px_to_um"], default["px_to_um"]), (0.88, 1.5, 1.14))
            self.assertEqual(from_metadata["metadata"]["positions"]["0"]["position_um"], [1.0, 2.0, -415.5])
            self.assertIsNone(CELLPOSE_SETTINGS.defaults()["px_to_um"])                   # unset: the metadata decides


class ImageStagesTests(unittest.TestCase):
    """The stages of one image come from the folder's stored run, as the video's come from its frames."""

    def test_the_stages_show_the_image_the_masks_and_the_measured_objects(self):
        import cv2

        from admet.engines.cellpose.debug import STAGES, image_stages

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "imgs"
            folder.mkdir()
            image = np.full((64, 96), 180, np.uint8)
            cv2.circle(image, (48, 32), 20, 90, -1)
            cv2.imwrite(str(folder / "set1_a01f03d4.png"), image)
            result_dir = Path(tmp) / "results" / "k"
            self.assertIn("Run the folder first", image_stages(folder, None, 3)["error"])
            self.assertIn("Run the folder first", image_stages(folder, result_dir, 3)["error"])
            cache = Cache(load_config(), cache_dir=result_dir)
            ring = ",".join(f"{48 + int(20 * np.cos(a))},{32 + int(20 * np.sin(a))}" for a in np.linspace(0, 6.2, 24))
            cache.save_frame("set1_a01f03d4.png", image, [ring])
            self.assertTrue(cache.has_frame("set1_a01f03d4.png"))

            stages = image_stages(folder, result_dir, 3, px_to_um=0.88)

            self.assertEqual(stages["error"], "")
            self.assertEqual(tuple(stages["images"]), STAGES)
            self.assertEqual(stages["count"], 1)
            self.assertTrue(all(img.shape == (64, 96, 3) for img in stages["images"].values()))
            self.assertFalse(np.array_equal(stages["images"]["masks"], stages["images"]["image"]))   # the mask is filled
            self.assertFalse(np.array_equal(stages["images"]["objects"], stages["images"]["image"]))  # outlined, sized
            self.assertIn("No image 9", image_stages(folder, result_dir, 9)["error"])


class CellposeHelperTests(unittest.TestCase):
    def test_load_config_returns_builtin_defaults(self):
        config = load_config()

        self.assertEqual(config["min_droplet_diameter"], 80)
        self.assertTrue(config["cache"]["enabled"])
        self.assertEqual(config["cache"]["max_entries"], 100)
        self.assertEqual(config["settings"]["dilution"], 500)
        # each call returns an independent copy
        self.assertIsNot(load_config(), config)

    def test_cache_uses_configurable_dir_and_inclusion_hash_inputs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / "cellpose-cache"
            config = {
                "cellpose_flow_threshold": 0.4,
                "cellpose_cellprob_threshold": 0.0,
                "min_droplet_diameter": 80,
                "max_droplet_diameter": 200,
                "erosion_pixels": 5,
                "kernel_size": 7,
                "tophat_threshold": 30,
                "min_inclusion_area": 7,
                "max_inclusion_area": 50,
                "edge_buffer": 5,
                "px_to_um": 1.14,
                "cache": {"enabled": True, "max_entries": 1, "dir": str(cache_dir)},
            }

            cache = Cache(config)
            cache.save_frame(
                "field-001.tif",
                np.array([[1, 2], [3, 4]], dtype=np.uint8),
                [(10, 12, 20)],
            )

            self.assertEqual(cache.cache_dir, cache_dir)
            self.assertTrue(cache.is_valid("field-001.tif"))
            cached = cache.load_frame("field-001.tif")
            self.assertTrue(
                np.array_equal(cached["min_projection"], np.array([[1, 2], [3, 4]]))
            )
            self.assertEqual(cached["droplet_coords"], [(10, 12, 20)])

            changed = dict(config)
            changed["min_inclusion_area"] = 9
            self.assertNotEqual(cache.get_config_hash(), Cache(changed).get_config_hash())

    def test_cache_preserves_string_coordinates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = Cache(
                {
                    "px_to_um": 1.14,
                    "cache": {"enabled": True, "max_entries": 10, "dir": tmpdir},
                }
            )

            cache.save_frame(
                "field-001.tif",
                np.array([[1, 2], [3, 4]], dtype=np.uint8),
                ["10,12,20,12,20,22"],
            )
            cached = cache.load_frame("field-001.tif")

        self.assertEqual(cached["droplet_coords"], ["10,12,20,12,20,22"])

    def test_coordinate_values_accept_cached_tuple_coordinates(self):
        self.assertEqual(_coordinate_values("10,12,20,12"), [10.0, 12.0, 20.0, 12.0])
        self.assertEqual(_coordinate_values((10, 12, 20, 12)), [10.0, 12.0, 20.0, 12.0])
        self.assertEqual(_coordinate_values(("10,12", "20,12")), [10.0, 12.0, 20.0, 12.0])

    def test_cache_default_dir_is_external_to_project(self):
        cache = Cache({"cache": {"enabled": True}})

        self.assertEqual(cache.cache_dir, Path.home() / ".admet-cache" / "cellpose")

    def test_field_cells_supports_serpentine_vertical_layout(self):
        cells = field_cells(6, cols=2, rows=3, pattern="SerpentineVertical")

        self.assertEqual(cells, [(0, 0), (1, 0), (2, 0), (2, 1), (1, 1), (0, 1)])

    def test_build_layout_parses_evos_scanprotocol(self):
        xml = """\
<ScanProtocol>
  <FieldSequencePattern>SerpentineVertical</FieldSequencePattern>
  <Extents>
    <Point><_x>0</_x><_y>0</_y></Point>
    <Point><_x>100</_x><_y>0</_y></Point>
    <Point><_x>100</_x><_y>200</_y></Point>
    <Point><_x>0</_x><_y>200</_y></Point>
  </Extents>
</ScanProtocol>
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            protocol = Path(tmpdir) / "sample.scanprotocol"
            protocol.write_text(xml, encoding="utf-8")

            layout = build_layout(tmpdir, n_fields=6)

        self.assertIsNotNone(layout)
        self.assertEqual(layout["pattern"], "SerpentineVertical")
        self.assertEqual(layout["cols"], 2)
        self.assertEqual(layout["rows"], 4)
        self.assertEqual(layout["cells"][3], [3, 0])

    def test_update_results_with_inclusions_counts_points_and_skips_disabled(self):
        results = [
            {"frame": 0, "droplet_id": 1, "center_x": 10, "center_y": 10, "diameter_px": 20},
            {"frame": 0, "droplet_id": 2, "center_x": 100, "center_y": 100, "diameter_px": 10},
            {"frame": 1, "droplet_id": 3, "center_x": 30, "center_y": 30, "diameter_px": 10},
        ]
        inclusions = {
            0: [(10, 10), (19, 10), (30, 30)],
            1: [(31, 31)],
        }

        corrected = update_results_with_inclusions(
            results,
            inclusions,
            disabled_droplets={0: {2}},
        )

        self.assertEqual([row["droplet_id"] for row in corrected], [1, 3])
        self.assertEqual([row["inclusions"] for row in corrected], [2, 1])
        self.assertEqual([row["detected"] for row in corrected], [True, True])

    def test_detection_parses_and_groups_evos_filenames(self):
        detector = CellposeDetection(use_cache=False)

        self.assertEqual(detector.parse_filename("image_z01_a01f05d4.tif"), (1, 5))
        self.assertEqual(detector.parse_filename("image_a01f10d4.tif"), (0, 10))
        self.assertEqual(detector.parse_filename("not-a-field.tif"), (0, None))

        with tempfile.TemporaryDirectory() as tmpdir:
            for name in ("image_z02_a01f05d4.tif", "image_z01_a01f05d4.tif", "skip.tif"):
                (Path(tmpdir) / name).touch()

            groups = detector.load_and_group_images(tmpdir)

        self.assertEqual(list(groups), [5])
        self.assertEqual([z_index for z_index, _ in groups[5]], [1, 2])

    def test_missing_cellpose_raises_import_error(self):
        detector = CellposeDetection(use_cache=False)
        original_import = __import__

        def fake_import(name, *args, **kwargs):
            if name == "cellpose.models":
                raise ImportError("cellpose unavailable")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import), self.assertRaises(
            CellposeUnavailableError
        ):
            detector.detect_droplets_cellpose(np.zeros((4, 4), dtype=np.uint8))

    def test_cellpose_engine_rejects_missing_input_dir(self):
        with self.assertRaisesRegex(ValueError, "requires input 'input_dir'"):
            create_engine(CELLPOSE_SETTINGS).run(
                RunJob(
                    id="job-cellpose",
                    engine="cellpose",
                    action="run_analysis",
                    inputs={"mask": Path("wrong.tif")},
                )
            )

    def test_cellpose_engine_writes_raw_rows_to_job_sink(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            input_dir = Path(tmpdir) / "empty-sample"
            raw_path = Path(tmpdir) / "analysis" / "raw.jsonl"
            cache_dir = Path(tmpdir) / "cache" / "cellpose"
            input_dir.mkdir()

            with JsonlRunSink(raw_path) as sink:
                result = create_engine(CELLPOSE_SETTINGS).run(
                    RunJob(
                        id="job-cellpose",
                        engine="cellpose",
                        action="run_analysis",
                        inputs={"input_dir": input_dir},
                        cache_dir=cache_dir,
                        sink=sink,
                        metadata={"file_id": "image-dir-1", "item_id": "sample-1"},
                    )
                )

            self.assertEqual(result.status, "complete")
            self.assertEqual(result.metadata["sample_id"], "empty-sample")
            self.assertEqual(result.metadata["droplet_count"], 0)
            self.assertEqual(result.metadata["row_count"], 1)
            self.assertEqual(result.metadata["analysis_context"]["bead_count"], 6.5e5)
            self.assertTrue(raw_path.is_file())
            rows = [
                json.loads(line)
                for line in raw_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(rows[0]["kind"], "run_context")
            self.assertEqual(rows[0]["values"]["dilution"], 500)
            self.assertEqual(Path(result.metadata["cache_dir"]), cache_dir)


if __name__ == "__main__":
    unittest.main()
