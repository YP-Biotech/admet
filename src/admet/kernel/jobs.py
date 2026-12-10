"""The jobs index of a home: every job the kernel took, as a row of admet.db, so the jobs survive a
restart and ``jobs`` lists them. The row is the index (id, name, state, the runs it opened, when
it was submitted, started and ended); the job's output and result stay in jobs/<id>/job.json."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

COLUMNS = ("name", "state", "runs", "submitted_at", "started_at", "ended_at")


class JobStore:
    def __init__(self, database: str | Path) -> None:
        self.path = Path(database)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, "
                           + ", ".join(f"{c} TEXT" for c in COLUMNS) + ")")
        return connection

    def save(self, entry: dict[str, Any]) -> None:
        """ENTRY (id and the index columns) kept, replacing the job's row."""
        values = [entry["id"]] + [json.dumps(list(entry.get("runs") or [])) if c == "runs" else str(entry.get(c) or "")
                                  for c in COLUMNS]
        connection = self._connect()
        try:
            with connection:
                connection.execute(f"INSERT OR REPLACE INTO jobs (id, {', '.join(COLUMNS)}) "
                                   f"VALUES ({', '.join('?' * (len(COLUMNS) + 1))})", values)
        finally:
            connection.close()

    def list(self) -> list[dict[str, Any]]:
        """Every job, oldest first."""
        if not self.path.is_file():
            return []
        connection = self._connect()
        try:
            rows = connection.execute(f"SELECT id, {', '.join(COLUMNS)} FROM jobs ORDER BY submitted_at, rowid").fetchall()
        except sqlite3.DatabaseError:
            return []
        finally:
            connection.close()
        found = []
        for row in rows:
            entry = dict(zip(("id", *COLUMNS), row))
            try:
                entry["runs"] = json.loads(entry["runs"] or "[]")
            except ValueError:
                entry["runs"] = []
            found.append(entry)
        return found
