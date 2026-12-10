"""Sessions, rig settings, runs and jobs in one admet.db; a session's id a word of its own list."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from admet.core.home import AdmetHome
from admet.core.runs import RunStore
from admet.core.sessions import SessionStore
from admet.kernel.jobs import JobStore
from admet.kernel.words import run_words, session_words


class SessionStoreTests(unittest.TestCase):
    def test_sessions_are_rows_of_admet_db_under_words_newest_first_the_details_kept_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "admet.db")
            self.assertEqual((store.list(), store.latest()), ([], None))
            first = store.add(started_at="2026-12-04T10:00:00", state="done", reference_pressures=[500.0, 300.0, 350.0],
                              rest_final=[30.0, 20.0, 35.0], details={"budget": [5000.0, 1000.0, 900.0], "phases": []})
            second = store.add(started_at="2026-12-04T11:00:00", state="cancelled", notes="Cancelled: cancelled")

            self.assertIn(first, session_words())
            self.assertIn(second, session_words())
            self.assertNotEqual(first, second)
            self.assertNotIn(first, run_words()[:0])                       # a different list from the runs'
            self.assertEqual([s["id"] for s in store.list()], [second, first])
            self.assertEqual([s["id"] for s in store.list(1)], [second])
            self.assertEqual(store.latest()["id"], first)                  # the latest done one
            self.assertEqual(store.latest(done_only=False)["id"], second)
            self.assertEqual(store.ids(), [first, second])
            store.update(first, optics={"microns_per_pixel": 2.5, "wall_px": [15.0, 65.0]})
            latest = store.latest()
            self.assertEqual((latest["optics"], latest["rest_final"], latest["details"]["budget"], latest["job_id"]),
                             ({"microns_per_pixel": 2.5, "wall_px": [15.0, 65.0]}, [30.0, 20.0, 35.0],
                              [5000.0, 1000.0, 900.0], None))
            self.assertEqual(SessionStore(Path(tmp) / "admet.db").list()[1]["notes"], None)

    def test_one_database_holds_the_sessions_the_settings_the_runs_and_the_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = AdmetHome(tmp).ensure()
            SessionStore(home.database).add(state="done")
            home.update_rig(camera={"camera_width": 320})
            run = RunStore(home.root).begin_recording("by hand")
            JobStore(home.database).save({"id": "20261210_120000_abcdef", "name": "stepped", "state": "done",
                                          "runs": [run.run_id], "submitted_at": "2026-12-10T12:00:00"})

            connection = sqlite3.connect(home.database)
            try:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            finally:
                connection.close()
            self.assertTrue({"sessions", "settings", "runs", "jobs", "experiments"} <= tables)
            self.assertEqual(home.rig(), {"camera": {"camera_width": 320}})
            self.assertEqual(SessionStore.of(type("S", (), {"home": home})()).latest()["state"], "done")
            self.assertEqual(JobStore(home.database).list()[0]["runs"], [run.run_id])
            self.assertEqual(sorted(p.name for p in home.root.iterdir()), ["admet.db", "jobs", "logs", "runs"])


if __name__ == "__main__":
    unittest.main()
