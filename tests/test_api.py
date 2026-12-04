import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from time import monotonic

import pytest

pytest.importorskip("fastapi")
from httpx2 import ASGITransport, AsyncClient

from repofix.api import create_app
from repofix.api_runs import RunStore


FIXTURE = """
import json, signal, sys, time
from pathlib import Path

root = Path(sys.argv[1])
strategy = sys.argv[2]
evidence = root / "repair-fixture"
evidence.mkdir()

def finish(status, completed, exit_code):
    summary = {"status": status, "evidence": str(evidence), "agent_completed": completed,
               "visible_passed": completed, "stop_reason": "fixture"}
    (evidence / "run.json").write_text(json.dumps(summary))
    (evidence / "patch.diff").write_text("patch" if completed else "")
    print(json.dumps(summary), flush=True)
    raise SystemExit(exit_code)

signal.signal(signal.SIGTERM, lambda *_: finish("cancelled", False, 143))
(root / "started").touch()
while not (root / "release").exists():
    time.sleep(0.02)
if strategy == "b0":
    finish("incomplete", False, 1)
finish("completed", True, 0)
"""


async def eventually(check):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        result = check()
        if result:
            return result
        await asyncio.sleep(0.025)
    raise AssertionError("Expected API transition did not occur")


@pytest.fixture
def app_fixture(tmp_path):
    task = tmp_path / "task.json"
    task.write_text(json.dumps({
        "schema_version": 1, "task_id": "fixture", "base_commit": "a" * 40, "repo_snapshot_hash": "sha256:" + "1" * 64,
        "image_digest": "sha256:" + "2" * 64, "issue": "Fixture task.", "allowed_paths": [],
        "test_profile": {"id": "visible", "argv": ["python", "-V"]},
    }))
    worker = tmp_path / "worker.py"
    worker.write_text(FIXTURE)
    output = tmp_path / "service"

    def command(task_id, strategy, folder):
        assert task_id == "fixture"
        return [sys.executable, "-B", str(worker), str(folder), strategy]

    return create_app(task, tmp_path, output, command_factory=command), output


def test_submit_is_idempotent_and_events_replay_after_cursor(app_fixture):
    app, output = app_fixture

    async def scenario():
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            responses = await asyncio.gather(*(
                client.post("/runs", json={"task_id": "fixture"}, headers={"Idempotency-Key": "one"})
                for _ in range(4)
            ))
            assert all(response.status_code == 202 for response in responses)
            [run_id] = {response.json()["run_id"] for response in responses}
            conflict = await client.post("/runs", json={"task_id": "fixture", "strategy": "b1"},
                                         headers={"Idempotency-Key": "one"})
            assert conflict.status_code == 409
            assert (await client.post("/runs", json={"task_id": "unknown"})).status_code == 404
            assert (await client.post("/runs", json={"task_id": "fixture", "argv": ["python"]})).status_code == 422
            folder = output / "runs" / run_id
            await eventually(lambda: (folder / "started").exists())
            (folder / "release").touch()
            events = await asyncio.wait_for(client.get(f"/runs/{run_id}/events"), timeout=5)
            frames = [frame.splitlines() for frame in events.text.strip().split("\n\n")]
            assert events.headers["content-type"].startswith("text/event-stream")
            assert [json.loads(frame[2].removeprefix("data: "))["status"] for frame in frames] == [
                "queued", "running", "succeeded",
            ]
            cursor = frames[0][0].removeprefix("id: ")
            replay = await client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": cursor})
            assert replay.text == "\n\n".join("\n".join(frame) for frame in frames[1:]) + "\n\n"
            result = (await client.get(f"/runs/{run_id}")).json()["result"]
            assert result["agent_completed"] and result["visible_passed"]
            assert result["patch_ref"] == "repair-fixture/patch.diff"
            assert result["trace_ref"] == "repair-fixture/run.json"
            assert "resolved" not in result

    asyncio.run(scenario())
    assert len(list((output / "runs").iterdir())) == 1


def test_cancel_signals_running_child_and_skips_queued_child(app_fixture):
    app, output = app_fixture

    async def scenario():
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            url = "/runs"
            active = (await client.post(url, json={"task_id": "fixture"})).json()["run_id"]
            active_dir = output / "runs" / active
            await eventually(lambda: (active_dir / "started").exists())
            pending = (await client.post(url, json={"task_id": "fixture", "strategy": "b0"})).json()["run_id"]
            assert (await client.post(f"{url}/{pending}/cancel")).json()["status"] == "cancelled"
            assert (await client.post(f"{url}/{active}/cancel")).json()["status"] == "cancelling"
            store = RunStore(output / "runs.sqlite3")
            await eventually(lambda: store.get(active)["status"] == "cancelled")
            result = (await client.get(f"{url}/{active}")).json()["result"]
            assert result["cli_exit_code"] == 143 and result["cli_status"] == "cancelled"
            assert not result["agent_completed"]
            assert (active_dir / result["patch_ref"]).read_bytes() == b""
            assert not (output / "runs" / pending).exists()
            assert (await client.post(f"{url}/{active}/cancel")).json()["status"] == "cancelled"

    asyncio.run(scenario())


def test_sse_disconnect_leaves_worker_running(app_fixture):
    app, output = app_fixture

    async def scenario():
        async with app.router.lifespan_context(app):
            store = RunStore(output / "runs.sqlite3")
            run_id = store.submit("fixture", "b0", None)["run_id"]
            folder = output / "runs" / run_id
            sent = asyncio.Event()
            received = False

            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await sent.wait()
                return {"type": "http.disconnect"}

            frames = []

            async def send(message):
                if message["type"] == "http.response.body" and b"event: status" in message["body"]:
                    frames.append(message["body"])
                    sent.set()

            path = f"/runs/{run_id}/events"
            scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "scheme": "http",
                     "root_path": "", "query_string": b"", "headers": [], "http_version": "1.1",
                     "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8000),
                     "asgi": {"version": "3.0", "spec_version": "2.3"}}
            await asyncio.wait_for(app(scope, receive, send), timeout=2)
            assert frames and store.get(run_id)["status"] in {"queued", "running"}
            await eventually(lambda: (folder / "started").exists())
            (folder / "release").touch()
            await eventually(lambda: store.get(run_id)["status"] == "unresolved")

    asyncio.run(scenario())


def test_restart_keeps_terminal_metadata_and_marks_unfinished_runs_interrupted(app_fixture):
    app, output = app_fixture
    output.mkdir()
    store = RunStore(output / "runs.sqlite3")
    store.initialize()
    completed = store.submit("fixture", "b2", "done")["run_id"]
    assert store.claim()["run_id"] == completed
    store.finish(completed, "succeeded", {"cli_exit_code": 0})
    unrestored = store.submit("fixture", "b2", "old")["run_id"]
    assert store.claim()["run_id"] == unrestored
    async def scenario():
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(f"/runs/{completed}")).json()["status"] == "succeeded"
            assert (await client.get(f"/runs/{unrestored}")).json()["status"] == "interrupted"
            value = (await client.get(f"/runs/{unrestored}/events")).text
            assert '"status": "interrupted"' in value
            assert not (output / "runs" / unrestored).exists()

    asyncio.run(scenario())
    with sqlite3.connect(output / "runs.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (2,)
