"""Single-worker run metadata and execution for the local RepoFix API."""

import asyncio
import json
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from signal import SIGINT, SIGTERM
from uuid import uuid4


TERMINAL = {"succeeded", "unresolved", "failed", "cancelled", "interrupted"}
POLL_SECONDS = 0.1


class IdempotencyConflict(ValueError):
    pass


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _public(row):
    return {
        "run_id": row["id"], "task_id": row["task_id"], "strategy": row["strategy"],
        "status": row["status"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        "result": json.loads(row["result"]) if row["result"] is not None else None,
    }


class RunStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _connect(self, *, writing=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
            yield db

    def initialize(self):
        with self._connect(writing=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, task_id TEXT NOT NULL,
                strategy TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, result TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS run_events (
                seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS run_events_run ON run_events (run_id, seq)")
            rows = db.execute("SELECT id FROM runs WHERE status IN ('queued', 'running', 'cancelling')").fetchall()
            for row in rows:
                self._transition(db, row["id"], "interrupted")

    def _event(self, db, run_id):
        run = _public(db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())
        db.execute("INSERT INTO run_events (run_id, payload) VALUES (?, ?)", (run_id, json.dumps(run)))
        return run

    def _transition(self, db, run_id, status, result=None):
        db.execute("UPDATE runs SET status = ?, updated_at = ?, result = ? WHERE id = ?",
                   (status, _timestamp(), json.dumps(result) if result is not None else None, run_id))
        return self._event(db, run_id)

    def submit(self, task_id, strategy, idempotency_key):
        with self._connect(writing=True) as db:
            prior = db.execute("SELECT * FROM runs WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if prior is not None:
                if (prior["task_id"], prior["strategy"]) != (task_id, strategy):
                    raise IdempotencyConflict
                return _public(prior)
            run_id, timestamp = uuid4().hex, _timestamp()
            db.execute("""INSERT INTO runs (id, idempotency_key, task_id, strategy, status, created_at, updated_at)
                          VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
                       (run_id, idempotency_key, task_id, strategy, timestamp, timestamp))
            return self._event(db, run_id)

    def get(self, run_id):
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return _public(row) if row is not None else None

    def claim(self):
        with self._connect(writing=True) as db:
            queued = db.execute("SELECT id FROM runs WHERE status = 'queued' ORDER BY rowid LIMIT 1").fetchone()
            if queued is not None:
                return self._transition(db, queued["id"], "running")
            return None

    def cancel(self, run_id):
        with self._connect(writing=True) as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            if row["status"] == "queued":
                return self._transition(db, run_id, "cancelled")
            if row["status"] == "running":
                return self._transition(db, run_id, "cancelling")
            return _public(row)

    def finish(self, run_id, status, result=None):
        with self._connect(writing=True) as db:
            row = db.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is not None and row["status"] in {"running", "cancelling"}:
                self._transition(db, run_id, status, result)

    def events_after(self, run_id, cursor):
        with self._connect() as db:
            current = db.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
            rows = db.execute("SELECT seq, payload FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq",
                              (run_id, cursor)).fetchall()
            return rows, current["status"] in TERMINAL


def _worker_result(directory, exit_code, cancelled):
    machine_report = {}
    try:
        parsed = json.loads((directory / "cli.json").read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            machine_report = parsed
    except (OSError, ValueError):
        pass

    cli_status = machine_report.get("status")
    result = {
        "cli_exit_code": exit_code, "cli_status": cli_status,
        "agent_completed": machine_report.get("agent_completed") is True,
        "visible_passed": machine_report.get("visible_passed") is True,
        "stop_reason": machine_report.get("stop_reason"),
    }
    raw_path = machine_report.get("evidence")
    if isinstance(raw_path, str):
        evidence = Path(raw_path).resolve()
        if evidence.is_relative_to(directory):
            for key, filename in (("trace_ref", "run.json"), ("patch_ref", "patch.diff")):
                artifact = evidence / filename
                if artifact.is_file() and artifact.resolve().is_relative_to(directory):
                    result[key] = artifact.relative_to(directory).as_posix()

    if (cli_status == "cancelled" and exit_code in (128 + SIGINT, 128 + SIGTERM)) or (
        cancelled and exit_code == -SIGTERM
    ):
        return "cancelled", result
    if exit_code == 0 and cli_status == "completed" and result["agent_completed"] and result["visible_passed"]:
        return "succeeded", result
    if exit_code == 1 and cli_status == "incomplete":
        return "unresolved", result
    return "failed", result


async def run_worker(store, directory, command_factory, stopping):
    while not stopping.is_set():
        run = store.claim()
        if run is None:
            await asyncio.sleep(POLL_SECONDS)
            continue
        run_id = run["run_id"]
        location = directory / run_id
        if store.get(run_id)["status"] == "cancelling":
            store.finish(run_id, "cancelled")
            continue

        try:
            location.mkdir(mode=0o700)
            argv = command_factory(run["task_id"], run["strategy"], location)
            with (location / "cli.json").open("wb") as stdout, (location / "stderr.log").open("wb") as stderr:
                child = await asyncio.create_subprocess_exec(
                    *argv, stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL, process_group=0,
                )
                signalled = False
                while child.returncode is None:
                    if not signalled and (stopping.is_set() or store.get(run_id)["status"] == "cancelling"):
                        signalled = True
                        try:
                            child.send_signal(SIGTERM)
                        except ProcessLookupError:
                            pass
                    await asyncio.sleep(POLL_SECONDS)
                exit_code = await child.wait()
            status, result = _worker_result(location, exit_code, signalled)
        except (OSError, ValueError, KeyError) as error:
            status, result = "failed", {"runner_error": type(error).__name__}
        store.finish(run_id, status, result)
