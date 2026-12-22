"""A real runner on a real unix socket, and the real client run as its own process."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, Unpack

from teatree.agent_sandbox import runner
from teatree.agent_sandbox.identity import ChildIdentity
from teatree.agent_sandbox.runner import RunnerConfig, serve_one_run
from teatree.agent_sandbox.trust import TrustKeys
from tests._agent_sandbox_direct_client import SOCKET_SETTING

SRC = Path(__file__).resolve().parents[1] / "src"
DIRECT_CLIENT = Path(__file__).with_name("_agent_sandbox_direct_client.py")
PROBE_ENV = "import json, os; print(json.dumps(dict(os.environ)))"
ECHO_UPPER = "import sys; sys.stdout.write(sys.stdin.read().upper())"
EXIT_SEVEN = "import sys; sys.exit(7)"
TARGETS: Mapping[str, tuple[str, ...]] = {
    "probe": (sys.executable, "-c", PROBE_ENV),
    "upper": (sys.executable, "-c", ECHO_UPPER),
    "exit-seven": (sys.executable, "-c", EXIT_SEVEN),
    "python": (sys.executable, "-c"),
    "shell": ("/bin/bash",),
    "missing": ("/nonexistent/factory-agent-binary",),
}


@dataclass(slots=True)
class Slot:
    root: Path
    slot_dir: Path
    keys: TrustKeys
    cwd: Path
    config: RunnerConfig
    environment: Mapping[str, str]
    exit_codes: list[int] = field(default_factory=list)
    thread: threading.Thread | None = None
    pod_runners: list[threading.Thread] = field(default_factory=list)

    @property
    def socket(self) -> Path:
        return self.slot_dir / "runner.sock"

    def client_environment(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        return {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(SRC),
            SOCKET_SETTING: str(self.socket),
            "FACTORY_AGENT_TRUST_PRIVATE_KEY": str(self.keys.private),
            "FACTORY_AGENT_WORKSPACES_ROOT": str(self.config.cwd_root),
            **(extra or {}),
        }

    def client_command(self, target: str, *args: str) -> list[str]:
        return [sys.executable, str(DIRECT_CLIENT), target, *args]

    def client(
        self,
        target: str,
        *args: str,
        env: Mapping[str, str] | None = None,
        stdin: str = "",
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.client_command(target, *args),
            env=self.client_environment(env),
            cwd=cwd or self.cwd,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def serve(self) -> None:
        self.thread = threading.Thread(
            target=lambda: self.exit_codes.append(serve_one_run(self.config, self.environment)), daemon=True
        )
        self.thread.start()
        self.wait_until_listening()

    def wait_until_listening(self) -> None:
        for _ in range(500):
            if self.socket.exists():
                return
            threading.Event().wait(0.01)
        msg = "the runner never bound its socket"
        raise TimeoutError(msg)

    def wait_until_gone(self, seconds: float = 10.0) -> bool:
        runners = [*([self.thread] if self.thread else []), *self.pod_runners]
        deadline = time.monotonic() + seconds
        for running in runners:
            running.join(max(0.0, deadline - time.monotonic()))
        return not any(running.is_alive() for running in runners)

    def stop(self) -> None:
        """Let a run in flight finish, then stop a runner still waiting for one, as SIGTERM does."""
        if self.wait_until_gone(1.0):
            return
        runner.stop_requested.set()
        try:
            self.wait_until_gone()
        finally:
            runner.stop_requested.clear()


class SlotOptions(TypedDict, total=False):
    targets: Mapping[str, tuple[str, ...]]
    base_env: Mapping[str, str]
    child_identity: ChildIdentity
    run_temp_roots: tuple[Path, ...]


@contextmanager
def idle_slot(**options: Unpack[SlotOptions]) -> Iterator[Slot]:
    """A slot's directories and keys with no runner on it yet: a pod starts the runner for each run."""
    with tempfile.TemporaryDirectory(prefix="sbx") as scratch:
        root = Path(scratch)
        slot_dir = root / "slot-1"
        slot_dir.mkdir()
        cwd = root / "workspaces" / "ticket"
        cwd.mkdir(parents=True)
        keys = TrustKeys(private=root / "private" / "trust.key", public=root / "trust" / "worker.pub")
        keys.ensure()
        config = RunnerConfig(
            slot_dir=slot_dir,
            public_key=keys.public,
            targets=options.get("targets", TARGETS),
            cwd_root=root / "workspaces",
            child_identity=options.get("child_identity"),
            linger_seconds=0.0,
            handshake_seconds=2.0,
            kill_grace_seconds=0.3,
            run_temp_roots=options.get("run_temp_roots", ()),
        )
        environment = {"PATH": os.environ["PATH"], "SLOT_MARK": "slot-1", **options.get("base_env", {})}
        slot = Slot(root=root, slot_dir=slot_dir, keys=keys, cwd=cwd, config=config, environment=environment)
        try:
            yield slot
        finally:
            slot.stop()


@contextmanager
def running_slot(**options: Unpack[SlotOptions]) -> Iterator[Slot]:
    with idle_slot(**options) as slot:
        slot.serve()
        yield slot


def child_environment(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    return json.loads(result.stdout)


async def until_async(condition: Callable[[], bool], what: str, seconds: float = 20.0) -> None:
    """Wait on the event loop for *condition*, so tasks of the code under test keep running meanwhile."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


def until(condition: Callable[[], bool], what: str, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)
