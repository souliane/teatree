import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from time import monotonic, sleep

import pytest
from django.core.management import call_command

from teatree.agents.live_client import LiveClient, LiveOfflineError, WorkerSessionFacts
from teatree.generation import GENERATION_ENV

WORKER_SCRIPT = Path(__file__).with_name("live_scripted_worker.py")
WAIT_SECONDS = 20.0
POLL_SECONDS = 0.02


@dataclass(frozen=True)
class LiveCliRun:
    exit_code: int
    receipt: dict[str, object]
    stderr: str


def run_live(*argv: str) -> LiveCliRun:
    out, err = StringIO(), StringIO()
    try:
        call_command("live", *argv, "--json", stdout=out, stderr=err)
    except SystemExit as stop:
        exit_code = stop.code if isinstance(stop.code, int) else 1
    else:
        exit_code = 0
    return LiveCliRun(exit_code, json.loads(out.getvalue()) if out.getvalue() else {}, err.getvalue())


async def until(condition: Callable[[], bool], what: str) -> None:
    await asyncio.to_thread(wait_until, condition, what)


def wait_until(condition: Callable[[], bool], what: str) -> None:
    deadline = monotonic() + WAIT_SECONDS
    while not condition():
        if monotonic() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        sleep(POLL_SECONDS)


@dataclass(frozen=True)
class Worker:
    process: subprocess.Popen[bytes]
    event_log: Path
    output_log: Path

    def events(self) -> list[tuple[str, str]]:
        return [tuple(json.loads(line)) for line in self.event_log.read_text(encoding="utf-8").splitlines()]

    def output(self) -> str:
        return self.output_log.read_text(encoding="utf-8", errors="replace")

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()


@contextmanager
def running_worker(
    live_dir: Path, event_log: Path, *, task: int, generation: str, never_accept: bool = False
) -> Iterator[Worker]:
    event_log.write_text("", encoding="utf-8")
    output_log = event_log.with_suffix(".out")
    command = [sys.executable, str(WORKER_SCRIPT), str(live_dir), str(task), str(event_log)]
    if never_accept:
        command.append("--never-accept")
    env = {**os.environ, GENERATION_ENV: generation}
    with (
        output_log.open("wb") as output,
        subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=output, env=env) as process,
    ):
        worker = Worker(process, event_log, output_log)
        try:
            yield worker
        finally:
            worker.kill()


def session_of(client: LiveClient, task: int) -> WorkerSessionFacts | None:
    try:
        return next((row for row in client.sessions() if row["task"] == task), None)
    except LiveOfflineError:
        return None


def await_session(client: LiveClient, task: int, worker: Worker) -> WorkerSessionFacts:
    deadline = monotonic() + WAIT_SECONDS
    while (facts := session_of(client, task)) is None:
        if monotonic() > deadline:
            pytest.fail(f"task {task} never appeared on a live worker; its output:\n{worker.output()}")
        sleep(POLL_SECONDS)
    return facts
