"""Run the local FastAPI/SSE interface for a pre-registered RepoFix task."""

import argparse
import asyncio
import sys
from contextlib import asynccontextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from repofix.api_runs import IdempotencyConflict, POLL_SECONDS, RunStore, run_worker
from repofix.task import load_task


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1, max_length=128)
    strategy: Literal["b0", "b1", "b2"] = "b2"


def create_app(task_path, repo, output, *, sudo=False, direct=False, command_factory=None):
    task_path, repo, output = (Path(path).resolve() for path in (task_path, repo, output))
    task = load_task(task_path)
    runs = output / "runs"
    store = RunStore(output / "runs.sqlite3")

    if command_factory is None:
        def command_factory(task_id, strategy, location):
            if task != load_task(task_path) or task_id != task.task_id:
                raise ValueError("Registered task has changed")
            argv = [sys.executable, "-B", "-m", "repofix", "repair", str(task_path), "--repo", str(repo),
                    "--strategy", strategy, "--output-dir", str(location)]
            if sudo:
                argv.append("--sudo-non-interactive")
            if direct:
                argv.append("--direct")
            return argv

    @asynccontextmanager
    async def lifespan(_app):
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        runs.mkdir(mode=0o700, exist_ok=True)
        with (output / "worker.lock").open("a") as lock:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("A RepoFix API worker already owns this output directory") from error
            store.initialize()
            stopping = asyncio.Event()
            worker = asyncio.create_task(run_worker(store, runs, command_factory, stopping))
            try:
                yield
            finally:
                stopping.set()
                await worker

    app = FastAPI(title="RepoFix", lifespan=lifespan)

    @app.post("/runs", status_code=202)
    def submit(
        body: RunRequest,
        idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128)] = None,
    ):
        if body.task_id != task.task_id:
            raise HTTPException(404, "Task is not registered")
        try:
            return store.submit(body.task_id, body.strategy, idempotency_key)
        except IdempotencyConflict:
            raise HTTPException(409, "Idempotency-Key already belongs to a different request") from None

    @app.get("/runs/{run_id}")
    def status(run_id: str):
        run = store.get(run_id)
        if run is None:
            raise HTTPException(404, "Unknown run")
        return run

    @app.post("/runs/{run_id}/cancel")
    def cancel(run_id: str):
        run = store.cancel(run_id)
        if run is None:
            raise HTTPException(404, "Unknown run")
        return run

    @app.get("/runs/{run_id}/events")
    async def events(
        run_id: str,
        request: Request,
        last_event_id: Annotated[int | None, Header(ge=0, le=2**63 - 1)] = None,
    ):
        if store.get(run_id) is None:
            raise HTTPException(404, "Unknown run")

        async def stream():
            cursor = last_event_id or 0
            heartbeat = monotonic() + 15
            while not await request.is_disconnected():
                batch, complete = store.events_after(run_id, cursor)
                for row in batch:
                    cursor = row["seq"]
                    yield f"id: {cursor}\nevent: status\ndata: {row['payload']}\n\n"
                if complete:
                    return
                if monotonic() >= heartbeat:
                    yield ": keepalive\n\n"
                    heartbeat = monotonic() + 15
                await asyncio.sleep(POLL_SECONDS)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True, help="Trusted local task card")
    parser.add_argument("--repo", type=Path, required=True, help="Local Git repository for the registered task")
    parser.add_argument("--output-dir", type=Path, default=Path("workspaces/api"))
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--sudo", action="store_true", help="Use an existing sudo authorization for Docker")
    parser.add_argument("--direct", action="store_true", help="Use a direct connection to the model provider")
    args = parser.parse_args()
    app = create_app(args.task, args.repo, args.output_dir, sudo=args.sudo, direct=args.direct)
    uvicorn.run(app, host="127.0.0.1", port=args.port, workers=1, timeout_graceful_shutdown=15)


if __name__ == "__main__":
    main()
