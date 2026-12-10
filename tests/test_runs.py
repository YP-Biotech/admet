"""A run is a folder under the home's runs/, named by a word: its record, its timeline and its videos, nothing
pointing outside."""

import tempfile
import unittest
from pathlib import Path

from admet.core import rundb
from admet.core.runs import RECORD, RUN_ID, RunStore, run_name, run_videos
from admet.kernel.words import run_words


def plan(tag="", name="dropseq_3n", fields=None, condition=""):
    protocol = {"name": name, "steps": [{"name": "collect", "trigger_type": "time", "trigger_params": {"duration_s": 1}}]}
    if fields:
        protocol["measurements"] = fields
    return {"plan_id": "plan_1", "operation_id": "run_json_protocol", "tag": tag, "condition": condition, "state": "executing",
            "executed_at": "2026-11-18T18:30:00", "normalized_settings": {"protocol": protocol}}


class NameTests(unittest.TestCase):
    def test_a_name_is_folder_safe(self):
        self.assertEqual(run_name("Oil 3 / dSurf 2%"), "oil_3_dsurf_2")
        self.assertEqual(run_name(""), "run")
        self.assertEqual(run_name("x" * 80), "x" * 60)


class StoreTests(unittest.TestCase):
    def test_a_protocol_run_gets_a_word_for_its_folder_and_its_record_carries_the_name_and_the_rig(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(tmp)
            facts = {"session": "aardvark", "camera": {"camera_offset_x": 16}, "optics": {"microns_per_pixel": 2.5}}
            run = store.begin(plan(tag="Oil 3", fields={"mass": {"label": "Mass", "unit": "mg"}}, condition="oil"),
                              facts=facts)

            self.assertTrue(RUN_ID.fullmatch(run.run_id), run.run_id)
            self.assertIn(run.run_id, run_words())
            self.assertEqual(run.path, Path(tmp) / "runs" / run.run_id)
            record = rundb.read_record(run.ref)
            self.assertEqual((record["run_id"], record["name"], record["kind"], record["tag"], record["condition"]),
                             (run.run_id, "oil_3", "protocol", "Oil 3", "oil"))
            self.assertEqual((record["session"], record["camera"], record["optics"]),
                             ("aardvark", {"camera_offset_x": 16}, {"microns_per_pixel": 2.5}))
            self.assertEqual(record["measurements"], {"fields": {"mass": {"label": "Mass", "unit": "mg"}},
                                                      "values": {"mass": None}, "revision": 0})
            self.assertEqual((record["events"], record["calculations"], record["artifacts"], record["recordings"]),
                             ([], [], {}, []))
            self.assertEqual((run.sealed_path, RECORD), (run.path / "run.db", "run.db"))
            self.assertEqual(run.ref, f"{Path(tmp) / 'admet.db'}#{run.run_id}")
            [indexed] = rundb.run_index(store.database)
            self.assertEqual((indexed["label"], indexed["session"], indexed["state"], indexed["folder"], indexed["recordings"]),
                             ("Oil 3", "aardvark", "executing", run.run_id, []))

    def test_every_run_gets_an_unused_word_whatever_is_in_the_index_or_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(tmp)
            first = store.begin(plan())
            (Path(tmp) / "runs" / "otter").mkdir()                        # a folder the index does not know
            second = store.begin(plan())
            self.assertEqual((first.name, second.name), ("dropseq_3n", "dropseq_3n"))
            self.assertNotEqual(first.run_id, second.run_id)
            self.assertNotEqual(second.run_id, "otter")
            self.assertEqual(len(store.list()), 2)

    def test_a_recording_by_hand_is_a_run_too_and_a_command_s_run_names_its_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = RunStore(tmp).begin_recording("oil cap")
            record = run.read()
            self.assertEqual((record["kind"], record["state"], record["name"]), ("recording", "recording", "oil_cap"))
            self.assertIsNone(record["measurements"])
            self.assertTrue(record["started_at"])
            command = RunStore(tmp).begin_command("20261210_120000_abcdef", "stepped", facts={"session": "abbey"})
            record = command.read()
            self.assertEqual((record["kind"], record["job"], record["session"], record["name"]),
                             ("command", "20261210_120000_abcdef", "abbey", "stepped"))

    def test_each_recording_attached_to_a_run_is_its_next_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = RunStore(tmp).begin_command("job", "stepped")
            self.assertEqual((run.attach(), run.attach()), (f"{run.run_id}-1", f"{run.run_id}-2"))
            self.assertEqual(run.read()["recording_count"], 2)
            run.update(recordings=[{"recording_id": f"{run.run_id}-1", "video_path": f"{run.run_id}-1.avi"},
                                   {"recording_id": f"{run.run_id}-2", "video_path": f"{run.run_id}-2.avi"}],
                       recording={"recording_id": f"{run.run_id}-2", "video_path": f"{run.run_id}-2.avi"})
            self.assertEqual([v["video_path"] for v in run_videos(run.read())],
                             [f"{run.run_id}-1.avi", f"{run.run_id}-2.avi"])          # each once, the latest not twice
            [indexed] = rundb.run_index(Path(tmp) / "admet.db")
            self.assertEqual(indexed["recordings"], [f"{run.run_id}-1", f"{run.run_id}-2"])
            self.assertTrue(run.video_finished(f"{run.run_id}-2.avi", True, ""))
            self.assertTrue(all(v["encoded"] for v in (run.read()["recording"], run.read()["recordings"][1])))

    def test_the_list_names_runs_by_tag_then_protocol_then_label_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(tmp)
            tagged = store.begin(plan(tag="Oil 3", condition="oil"))
            tagged.update(executed_at="2026-11-18T10:00:00", state="completed")
            plain = store.begin(plan())
            plain.update(executed_at="2026-11-18T11:00:00", state="failed")
            by_hand = store.begin_recording("cap")
            by_hand.update(started_at="2026-11-18T12:00:00")

            listed = store.list()

            self.assertEqual([entry["name"] for entry in listed], ["cap", "dropseq_3n", "Oil 3"])
            self.assertEqual([entry["condition"] for entry in listed], ["", "", "oil"])        # the set the run was planned with
            self.assertEqual([entry["state"] for entry in listed], ["recording", "failed", "completed"])
            self.assertEqual(listed[2]["directory"], str(tagged.path))
            self.assertEqual([entry["measurements"] for entry in listed], [False, False, False])
            self.assertEqual([entry["recordings"] for entry in listed], [[], [], []])

    def test_only_a_run_id_opens_a_run_a_word_or_a_folder_name_of_0_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(tmp)
            run = store.begin(plan())
            self.assertEqual(store.open(run.run_id).path, run.path)
            for bad in ("../../elsewhere", "run_" + "a" * 32, "", None, "20261118_183000_Oil", "Otter", "otter-1"):
                with self.subTest(run_id=bad), self.assertRaisesRegex(ValueError, "invalid run ID"):
                    store.open(bad)
            for old in ("20261118_183000_gone", "otter2"):
                with self.assertRaises(LookupError):
                    store.open(old)
                self.assertFalse(store.exists(old))
            self.assertTrue(RUN_ID.fullmatch("20261118_183000_oil_3"))

    def test_a_missing_index_is_rebuilt_from_the_run_folders(self):
        from tests.rundb_helpers import set_timeline

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(tmp)
            done = store.begin(plan(tag="Oil 3"))
            set_timeline(done.ref, "timestamp,elapsed_s,flow_0_ul_min\n10:00:00.000,0.000,300\n10:00:00.100,0.100,301\n")
            done.update(state="completed")                                 # sealed into its folder
            store.begin(plan(tag="going")).update(state="executing")       # never sealed: nothing to rebuild from
            (Path(tmp) / "runs" / "stray").mkdir()
            (Path(tmp) / "admet.db").unlink()

            self.assertEqual(RunStore(tmp).list(), [])
            self.assertEqual(RunStore(tmp).rebuild(), [done.run_id])
            again = RunStore(tmp)
            self.assertEqual([entry["run_id"] for entry in again.list()], [done.run_id])
            self.assertEqual(again.open(done.run_id).read()["tag"], "Oil 3")
            self.assertEqual([row["flow_0_ul_min"] for row in rundb.timeline_rows(again.open(done.run_id).ref)], ["300", "301"])
            self.assertEqual(again.rebuild(), [])                          # known already


class RecordTests(unittest.TestCase):
    def test_only_events_that_change_something_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = RunStore(tmp).begin(plan())
            tick = {"state": "running", "outcome": "running", "step_index": 0, "step_name": "collect",
                    "confirmation_message": "", "error": "", "progress": 0.1, "monotonic": 1.0}
            self.assertTrue(run.event(tick))
            self.assertFalse(run.event({**tick, "progress": 0.5, "monotonic": 2.0}))      # a tick, not a change
            self.assertTrue(run.event({**tick, "confirmation_message": "ready?", "monotonic": 3.0}))
            self.assertTrue(run.event({**tick, "outcome": "completed", "monotonic": 4.0}))
            self.assertEqual([e["monotonic"] for e in run.read()["events"]], [1.0, 3.0, 4.0])

    def test_measurements_are_validated_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = RunStore(tmp).begin(plan(fields={"mass": {"label": "Mass", "unit": "mg"}}))
            self.assertEqual(run.measurements()["revision"], 0)
            self.assertEqual(run.measurements({"mass": 12.5})["values"], {"mass": 12.5})
            self.assertEqual(run.measurements()["revision"], 1)
            for bad in ({"unknown": 1}, {"mass": "12"}, {"mass": True}):
                with self.subTest(changes=bad), self.assertRaises(ValueError):
                    run.measurements(bad)
            with self.assertRaisesRegex(ValueError, "no measurements"):
                RunStore(tmp).begin(plan()).measurements()

    def test_results_are_appended_and_leave_the_inputs_digest_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = RunStore(tmp).begin(plan())
            before = run.inputs_digest()
            kept = run.add_result({"calculation_id": "recording_summary", "result": {"ok": True}})
            self.assertEqual(run.inputs_digest(), before)                       # a result is not an input
            self.assertEqual(run.result(kept["id"])["result"], {"ok": True})
            self.assertEqual(len(run.results()), 1)
            run.update(state="completed")
            self.assertNotEqual(run.inputs_digest(), before)                    # the record itself is

    def test_a_finished_video_is_noted_in_its_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = RunStore(tmp).begin(plan())
            run.update(artifacts={"videos": [{"step": 1, "video_path": "oil_step01_x.avi"}]})
            self.assertTrue(run.video_finished("oil_step01_x.avi", True, ""))
            self.assertFalse(run.video_finished("other.avi", True, ""))
            self.assertTrue(run.read()["artifacts"]["videos"][0]["encoded"])
            run.update(recording={"video_path": "cap_1.avi"})
            self.assertTrue(run.video_finished("cap_1.avi", False, "no ffmpeg"))
            self.assertEqual(run.read()["recording"]["encode_error"], "no ffmpeg")


if __name__ == "__main__":
    unittest.main()
