"""The sessions of a home: every session setup, done or not, as a row of admet.db, its id a word.

A session is what setup leaves on the rig: the reference flows and pressures, the rest pressures
measured and final, both primes, the camera's region and the optics, the liquid budget and the
whole record in ``details``. A run carries its session's id and nothing of it twice.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Any


class SessionStore:
    COLUMNS = ("started_at", "finished_at", "job_id", "state", "reference_flows", "reference_pressures",
               "rest_measured", "rest_final", "prime1", "prime2", "camera", "optics", "notes", "details")
    JSON = {"reference_flows", "reference_pressures", "rest_measured", "rest_final", "prime1", "prime2", "camera",
            "optics", "details"}

    def __init__(self, database: str | Path) -> None:
        self.path = Path(database)

    @classmethod
    def of(cls, service: Any) -> SessionStore:
        return cls(service.home.database)

    @contextlib.contextmanager
    def _connect(self) -> Any:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, "
                                   + ", ".join(f"{c} TEXT" for c in self.COLUMNS) + ")")
                yield connection
        finally:
            connection.close()

    def ids(self) -> list[str]:
        with self._connect() as connection:
            return [row["id"] for row in connection.execute("SELECT id FROM sessions ORDER BY rowid")]

    def add(self, **row: Any) -> str:
        """A new session under an unused word; the word."""
        from admet.kernel.words import new_session_id

        values = [json.dumps(row.get(c)) if c in self.JSON else row.get(c) for c in self.COLUMNS]
        with self._connect() as connection:
            taken = [found["id"] for found in connection.execute("SELECT id FROM sessions")]
            word = new_session_id(taken)
            connection.execute(f"INSERT INTO sessions (id, {', '.join(self.COLUMNS)}) "
                               f"VALUES ({', '.join('?' * (len(self.COLUMNS) + 1))})", [word, *values])
        return word

    def import_session(self, row: dict[str, Any]) -> None:
        """Import the session identity recorded by the originating rig."""
        values = [json.dumps(row.get(c)) if c in self.JSON else row.get(c) for c in self.COLUMNS]
        with self._connect() as db:
            db.execute(f"INSERT OR IGNORE INTO sessions (id, {', '.join(self.COLUMNS)}) "
                       f"VALUES ({', '.join('?' * (len(values) + 1))})", [row["id"], *values])

    def update(self, row_id: str, **fields: Any) -> None:
        """The session ROW_ID's FIELDS replaced."""
        names = [name for name in fields if name in self.COLUMNS]
        values = [json.dumps(fields[c]) if c in self.JSON else fields[c] for c in names]
        with self._connect() as connection:
            connection.execute(f"UPDATE sessions SET {', '.join(f'{c} = ?' for c in names)} WHERE id = ?",
                               [*values, str(row_id)])

    def list(self, limit: int = 20, *, done_only: bool = False) -> list[dict[str, Any]]:
        """The newest sessions first."""
        where = "WHERE state = 'done' " if done_only else ""
        with self._connect() as connection:
            rows = connection.execute(f"SELECT * FROM sessions {where}ORDER BY rowid DESC LIMIT ?",
                                      (int(limit),)).fetchall()
        return [{k: json.loads(row[k]) if k in self.JSON and row[k] is not None else row[k] for k in row.keys()}
                for row in rows]

    def latest(self, done_only: bool = True) -> dict[str, Any] | None:
        found = self.list(1, done_only=done_only)
        return found[0] if found else None
