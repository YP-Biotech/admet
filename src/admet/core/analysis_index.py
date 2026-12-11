"""The durable mapping from source recordings to reusable measurement sets."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path


def record_result(directory: Path, source: Path, metadata: dict) -> None:
    results = directory.parent
    if results.name != "results" or results.parent.name != "analyze":
        return
    home = results.parent.parent.resolve()
    source = source.resolve()
    path = source.relative_to(home).as_posix() if source.is_relative_to(home) else str(source)
    run_id = source.parent.name if source.parent.parent == home / "runs" else None
    with closing(sqlite3.connect(home / "admet.db", timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS analysis_results (
            result_id TEXT, source_path TEXT, run_id TEXT, engine TEXT, schema_version INTEGER,
            result_path TEXT, processing_settings TEXT, processed_at TEXT,
            PRIMARY KEY (result_id, source_path))""")
        db.execute("BEGIN IMMEDIATE")
        if "configuration" not in {row[1] for row in db.execute("PRAGMA table_info(analysis_results)")}:
            db.execute("ALTER TABLE analysis_results ADD COLUMN configuration TEXT")
        db.execute("INSERT OR REPLACE INTO analysis_results VALUES (?,?,?,?,?,?,?,?,?)", (
            directory.name, path, run_id, metadata["engine"], metadata.get("schema_version", 1),
            directory.resolve().relative_to(home).as_posix(), json.dumps(metadata.get("settings", {}), sort_keys=True),
            metadata.get("analyzed_at"), json.dumps(metadata.get("configuration", {}), sort_keys=True, default=str)))
