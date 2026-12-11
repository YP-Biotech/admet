"""Stream one job and its explicitly owned run and result directories to the submitting client."""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from contextlib import closing
import tempfile
import zipfile
from pathlib import Path

from admet.core.analysis_index import record_result
from admet.core.files import write_atomic
from admet.core.home import AdmetHome
from admet.core.runs import RunStore
from admet.core.sessions import SessionStore
from admet.kernel.jobs import JobStore


def ready(job):
    return job.state in ("done", "failed", "cancelled") and all(
        entry["state"] in ("done", "failed") for entry in job.analysis.values())


VIDEO_SUFFIXES = (".avi", ".part.avi")      # left out of a delivery unless asked for: the measurements travel


def stream(agent, job, output, *, videos=False):
    """JOB's delivery as a zip into OUTPUT: its folder, its runs' folders (the videos only with VIDEOS),
    their reports and measurement sets, the sessions they name, and a receipt."""
    home = agent.home
    files = {}
    sessions = set()
    def add(folder, nested=False):
        for path in folder.rglob("*") if nested else folder.glob("*"):
            rel = path.relative_to(home.root)
            if (path.is_file() and path.resolve().is_relative_to(folder.resolve())
                    and not any(part.startswith(".") for part in rel.parts)
                    and not path.name.endswith(("-wal", "-shm", ".tmp", ".part"))
                    and (videos or not path.name.endswith(VIDEO_SUFFIXES))):
                files[rel.as_posix()] = path
    add(job.folder, nested=True)
    for word in job.runs:
        run = agent.service.runs.open(word)
        if run.read().get("job") != job.id:
            raise ValueError(f"Run {word} does not belong to job {job.id}")
        sessions.add(run.read().get("session"))
        add(run.path)
        add(home.analyze_dir / "reports" / word, nested=True)
    results = []
    for entry in job.analysis.values():
        if entry.get("result_id") and entry["run"] in job.runs:
            directory = home.analyze_dir / "results" / entry["result_id"]
            add(directory, nested=True)
            # Gating summaries are local views of the raw measurements.
            files.pop((directory / "summary.json").relative_to(home.root).as_posix(), None)
            results.append({"result_id": directory.name, "source": f"runs/{entry['run']}/{entry['video']}"})
    session_rows = [s for s in SessionStore(home.database).list(-1) if s["id"] in sessions or s["job_id"] == job.id]
    receipt = {"schema_version": 1, "job": job.indexed(), "sessions": session_rows,
               "results": results, "files": sorted(files)}
    with zipfile.ZipFile(output, "w", allowZip64=True) as archive:
        archive.writestr("receipt.json", json.dumps(receipt))
        for name, path in files.items():
            if path == job.folder / "job.json":
                archive.writestr(name, json.dumps(job.summary(lines=2000), default=str))
            else:
                archive.write(path, name)


def receive(archive_path, root, job_id):
    """Validate the complete archive in staging before publishing its files and receipt."""
    home = AdmetHome(root).ensure()
    with tempfile.TemporaryDirectory(dir=home.root, prefix=".delivery-") as temp, zipfile.ZipFile(archive_path) as archive:
        stage = Path(temp)
        receipt = json.loads(archive.read("receipt.json"))
        job = receipt["job"]
        if job["id"] != job_id or set(archive.namelist()) != set(receipt["files"]) | {"receipt.json"}:
            raise ValueError("Incomplete or mismatched delivery")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
            raise ValueError("Invalid job id")
        from admet.core.runs import RUN_ID
        if any(not RUN_ID.fullmatch(word) for word in job["runs"]):
            raise ValueError("Invalid run id")
        for item in receipt["results"]:
            source = Path(item["source"])
            if (not re.fullmatch(r"[0-9a-f]{24}", item["result_id"]) or len(source.parts) != 3 or
                    source.parts[0] != "runs" or source.parts[1] not in job["runs"] or source.name in (".", "..")):
                raise ValueError("Invalid result identity")
        roots = [Path("jobs") / job_id, *(Path("runs") / word for word in job["runs"]),
                 *(Path("analyze/reports") / word for word in job["runs"]),
                 *(Path("analyze/results") / item["result_id"] for item in receipt["results"])]
        for name in receipt["files"]:
            rel = Path(name)
            if (rel.is_absolute() or any(part.startswith(".") for part in rel.parts) or "\\" in name or
                    not any(rel.is_relative_to(base) for base in roots) or
                    not (home.root / rel).resolve().is_relative_to(home.root.resolve())):
                raise ValueError(f"Invalid delivery path {name}")
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as source, path.open("wb") as dest:
                shutil.copyfileobj(source, dest, length=1024 * 1024)
        state = json.loads((stage / "jobs" / job_id / "job.json").read_text(encoding="utf-8"))
        if (state["id"] != job_id or state["runs"] != job["runs"] or
                state["state"] not in ("done", "failed", "cancelled")):
            raise ValueError("Job state does not match its delivery")
        # Serialize publication across receiver processes sharing the same home.
        with closing(sqlite3.connect(home.root / ".delivery-lock", timeout=120)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            return _publish(home, stage, receipt, job_id)


def _publish(home, stage, receipt, job_id):
    job = receipt["job"]
    existing_script = home.jobs_dir / job_id / "script.py"
    if existing_script.exists() and existing_script.read_bytes() != (stage / "jobs" / job_id / "script.py").read_bytes():
        raise ValueError("Job ID already belongs to another submission")
    sessions = SessionStore(home.database)
    known = {row["id"]: row for row in sessions.list(-1)}
    for row in receipt["sessions"]:
        prior = known.get(row["id"])
        if prior and (prior["job_id"], prior["started_at"]) != (row["job_id"], row["started_at"]):
            raise ValueError(f"Session {row['id']} already belongs to another setup")
    from admet.core.runs import sealed_record
    for word in job["runs"]:
        record = sealed_record(stage / "runs" / word)
        if record.get("job") != job_id or record.get("run_id") != word:
            raise ValueError(f"Missing or mismatched run record for {word}")
    for item in receipt["results"]:
        payload = stage / "analyze/results" / item["result_id"]
        metadata = json.loads((payload / "result.json").read_text(encoding="utf-8"))
        if not (payload / "rows.jsonl").is_file() or metadata.get("file_id") != item["result_id"]:
            raise ValueError("Missing or mismatched measurements")
    runs = RunStore(home.root)
    for word in job["runs"]:
        existing = home.runs_dir / word
        if existing.exists() and not runs.exists(word):
            runs.rebuild()
        if existing.exists() and not runs.exists(word):
            raise ValueError(f"Unindexed run folder already exists: {existing}")
        if runs.exists(word) and runs.open(word).read().get("job") != job_id:
            raise ValueError(f"Run {word} is already owned by another job in {home.root}")
    for name in receipt["files"]:
        dest = home.root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        (stage / name).replace(dest)
    runs.rebuild()
    for session in receipt["sessions"]:
        sessions.import_session(session)
    for item in receipt["results"]:
        directory = home.analyze_dir / "results" / item["result_id"]
        metadata = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        record_result(directory, home.root / item["source"], metadata)
    JobStore(home.database).save(job)
    folder = home.jobs_dir / job_id
    write_atomic(folder / "delivery.json", json.dumps(receipt, indent=2))
    return folder


def return_address(value):
    """A submitter supplies its own receiver's base URL and bearer credential."""
    from urllib.parse import urlsplit

    if not isinstance(value, dict):
        raise ValueError("return_to requires url and token")
    url = urlsplit(str(value.get("url") or ""))
    token = value.get("token")
    videos = bool(value.get("videos", False))
    if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path not in ("", "/") or not isinstance(token, str)
            or not token or "\r" in token or "\n" in token):
        raise ValueError("Invalid return_to URL or receiver token")
    _ = url.port
    return {"url": url.geturl().rstrip("/"), "token": token, "videos": videos}


def push(agent, job, destination):
    import http.client
    from urllib.parse import urlsplit

    address = urlsplit(destination["url"])
    transport = http.client.HTTPSConnection if address.scheme == "https" else http.client.HTTPConnection
    with tempfile.TemporaryFile(dir=agent.home.root) as archive:
        stream(agent, job, archive, videos=bool(destination.get("videos")))
        length = archive.tell()
        archive.seek(0)
        connection = transport(address.hostname, address.port, timeout=60)
        try:
            connection.request("POST", f"/deliveries/{job.id}", body=archive, headers={
                "Content-Type": "application/zip", "Content-Length": str(length),
                "Authorization": "Bearer " + destination["token"]})
            response = connection.getresponse()
            if response.status != 200 or json.loads(response.read(1024)).get("received") != job.id:
                raise ValueError(f"Receiver did not acknowledge job {job.id} (HTTP {response.status})")
        finally:
            connection.close()


def dispatch(agent):
    """Private pending receipts survive restarts. Retry until the receiver acknowledges the exact job."""
    import logging
    import time

    pending = agent.home.root / ".outbox"
    retry = {}
    while not agent._stop.is_set():
        for path in pending.glob("*.json"):
            job = agent.jobs.get(path.stem)
            attempts, after = retry.get(path, (0, 0))
            if not job or not ready(job) or time.monotonic() < after:
                continue
            try:
                destination = json.loads(path.read_text(encoding="utf-8"))
                push(agent, job, destination)
                write_atomic(job.folder / "sent.json", json.dumps({"received": job.id, "runs": job.runs, "url": destination["url"]}))
                path.unlink()
                retry.pop(path, None)
            except Exception:
                logging.getLogger(__name__).warning("Delivery of %s pending, retrying", job.id, exc_info=True)
                retry[path] = (attempts + 1, time.monotonic() + min(300, 5 * 2 ** min(attempts, 6)))
        agent._stop.wait(2)


def accept(agent, stream, length, job_id):
    if length <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("Invalid delivery length or job ID")
    with tempfile.TemporaryFile(dir=agent.home.root) as archive:
        while length:
            chunk = stream.read(min(1024 * 1024, length))
            if not chunk:
                raise ValueError("Incomplete delivery")
            archive.write(chunk)
            length -= len(chunk)
        archive.seek(0)
        return receive(archive, agent.home.root, job_id)
