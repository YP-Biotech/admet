"""Where admet keeps its things on this machine: one home, one database and the records.

    ~/.admet/          ADMET_HOME overrides it
      admet.db         the runs index and records, the sessions, the jobs, the rig's settings
      runs/<word>/     one folder per run: run.db, its recordings, sensor timeline and live QC report
      jobs/<id>/       job.json and script.py of each job
      logs/            agent.log
      protocols/       the control window's saved protocol definitions
      analyze/         measurement sets, processing settings, registry and derived reports

Copying runs/ carries every run; a home whose admet.db is missing rebuilds its index from them.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

ENV_HOME = "ADMET_HOME"
DB_NAME = "admet.db"
RIG_KEYS = ("acquisition_mode", "calibration", "profiles", "liquids", "optics", "camera", "qt_checkup", "export")
_SETTINGS = "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"


class AdmetHome:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser()

    @classmethod
    def resolve(cls, root: str | Path | None = None) -> AdmetHome:
        """The home asked for, else ADMET_HOME, else ~/.admet."""
        return cls(root or os.environ.get(ENV_HOME) or Path.home() / ".admet")

    @property
    def database(self) -> Path:
        return self.root / DB_NAME

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    @property
    def jobs_dir(self) -> Path:
        return self.root / "jobs"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def protocols_dir(self) -> Path:
        return self.root / "protocols"

    @property
    def analyze_dir(self) -> Path:
        return self.root / "analyze"

    def ensure(self) -> AdmetHome:
        for directory in (self.runs_dir, self.jobs_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        return self

    def _settings(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=10.0)
        connection.execute(_SETTINGS)
        return connection

    def rig(self) -> dict[str, Any]:
        """The rig's settings as kept in admet.db's settings table; empty until something is kept."""
        if not self.database.is_file():
            return {}
        try:
            connection = self._settings()
        except sqlite3.DatabaseError:
            return {}
        try:
            rows = connection.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
        except sqlite3.DatabaseError:
            return {}
        finally:
            connection.close()
        settings = {}
        for key, value in rows:
            try:
                settings[key] = json.loads(value)
            except ValueError:
                continue
        return settings

    def update_rig(self, **changes: Any) -> dict[str, Any]:
        """Keep these settings, in one transaction; a value of None removes its key."""
        unknown = sorted(set(changes) - set(RIG_KEYS))
        if unknown:
            raise KeyError(f"not rig settings: {', '.join(unknown)}")
        connection = self._settings()
        try:
            with connection:
                for key, value in changes.items():
                    if value is None:
                        connection.execute("DELETE FROM settings WHERE key = ?", (key,))
                    else:
                        connection.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                                           (key, json.dumps(value, sort_keys=True, ensure_ascii=False)))
        finally:
            connection.close()
        return self.rig()

    def __repr__(self) -> str:
        return f"AdmetHome({str(self.root)!r})"
