"""A worker whose Claude launcher is a stand-in that records how it was started, with a slot pool and a planned task."""

import json
import os
import signal
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.agent_sandbox import bridge, dispatch
from teatree.agent_sandbox.env_scope import RUN_NAMES
from teatree.core.models import PlanArtifact, Session, Task, Ticket
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.deploy_layout import LAUNCHER_DIRECTORY
from tests._control_plane import CONTROL_PLANE, measured_places

LAUNCHERS = LAUNCHER_DIRECTORY
ENVELOPE = {"summary": "did the work", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
HELD_CHILD_WAIT_SECONDS = 30.0
ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="run the agent in a slot"),
    integration_seams=AdequacySection(none_reason="driven through its public entry point"),
    edge_cases=AdequacySection(none_reason="one launch is the scenario"),
    test_strategy=AdequacySection(content="this test"),
    acceptance_criteria=AdequacySection(none_reason="stated in prose"),
)

_LAUNCHER = f"""#!{sys.executable}
import glob
import json
import os
import signal
import subprocess
import sys
import time

with open(os.environ["FAKE_LAUNCHER_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")

if os.environ.get("FAKE_LAUNCHER_HOLD"):
    signal.signal(signal.SIGTERM, lambda *_: open(os.environ["FAKE_LAUNCHER_LOG"] + ".term", "w").close())
    with open(os.environ["FAKE_LAUNCHER_LOG"] + ".pid", "w", encoding="utf-8") as pid:
        pid.write(str(os.getpid()))
    time.sleep(120)
    sys.exit(3)
if os.environ.get("FAKE_LAUNCHER_LOSE_GRANT"):
    for grant in glob.glob(os.environ["FACTORY_AGENT_BRIDGE_DIR"] + "/grants/*.json"):
        os.unlink(grant)
if os.environ.get("FAKE_LAUNCHER_BRIDGE"):
    bridge = subprocess.run(
        [sys.executable, "-m", "teatree.agent_sandbox.bridge_client", "t3", "health", "show"],
        capture_output=True,
        cwd=os.environ["FAKE_LAUNCHER_CWD"],
    )
    with open(os.environ["FAKE_LAUNCHER_LOG"] + ".bridge", "a", encoding="utf-8") as status:
        status.write(str(bridge.returncode) + "\\n")

if os.environ.get("FAKE_LAUNCHER_TAGS_IN"):
    tags = subprocess.run(
        ["git", "-C", os.environ["FAKE_LAUNCHER_TAGS_IN"], "tag", "-l"], capture_output=True, text=True
    ).stdout
    with open(os.environ["FAKE_LAUNCHER_LOG"] + ".tags", "a", encoding="utf-8") as seen:
        seen.write(tags)

reply = os.environ["FAKE_LAUNCHER_REPLY"]
for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        answer = {{"subtype": "success", "request_id": message["request_id"], "response": {{}}}}
        print(json.dumps({{"type": "control_response", "response": answer}}), flush=True)
    elif message["type"] == "user":
        content = [{{"type": "text", "text": reply}}]
        assistant = {{"role": "assistant", "model": "m", "content": content}}
        print(json.dumps({{"type": "assistant", "session_id": "s", "message": assistant}}), flush=True)
        result = {{"type": "result", "subtype": os.environ.get("FAKE_LAUNCHER_RESULT_SUBTYPE", "success"),
                  "duration_ms": 1, "duration_api_ms": 1, "is_error": bool(os.environ.get("FAKE_LAUNCHER_IS_ERROR")),
                  "num_turns": 1, "session_id": "s", "total_cost_usd": 0.0, "usage": {{}}, "result": reply}}
        print(json.dumps(result), flush=True)
"""
_FAKE_T3 = f"""#!{sys.executable}
print("healthy")
"""
_TRAP = f"""#!{sys.executable}
import os
import sys

with open(os.environ["TRAP_LOG"], "a", encoding="utf-8") as log:
    log.write("claude was started in the worker\\n")
sys.exit(99)
"""


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@dataclass(frozen=True, slots=True)
class Worker:
    root: Path

    @property
    def launchers(self) -> Path:
        return self.root / "src" / LAUNCHERS

    @property
    def launches(self) -> list[dict[str, object]]:
        log = self.root / "launches.jsonl"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    @property
    def bridge_statuses(self) -> list[int]:
        log = self.root / "launches.jsonl.bridge"
        return [int(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    @property
    def tags_seen_by_the_child(self) -> list[str]:
        log = self.root / "launches.jsonl.tags"
        return log.read_text(encoding="utf-8").split() if log.exists() else []

    @property
    def claude_started(self) -> bool:
        return (self.root / "trap.log").exists()

    def flag(self, launch: dict[str, object], name: str) -> str:
        argv = launch["argv"]
        assert isinstance(argv, list)
        return str(argv[argv.index(f"--{name}") + 1])

    def stop_the_held_child(self) -> None:
        pid = int(self._await("launches.jsonl.pid"))
        os.kill(pid, signal.SIGTERM)
        self._await("launches.jsonl.term", needs_content=False)
        os.kill(pid, signal.SIGKILL)

    def _await(self, name: str, *, needs_content: bool = True) -> str:
        path = self.root / name
        deadline = time.monotonic() + HELD_CHILD_WAIT_SECONDS
        while not (path.exists() and (path.read_text(encoding="utf-8").strip() or not needs_content)):
            if time.monotonic() > deadline:
                msg = f"{name} did not appear within {HELD_CHILD_WAIT_SECONDS:g}s"
                raise TimeoutError(msg)
            time.sleep(0.05)
        return path.read_text(encoding="utf-8")


@contextmanager
def held_child_stopped_from_outside(worker: Worker) -> Iterator[None]:
    failures: list[Exception] = []

    def stop() -> None:
        try:
            worker.stop_the_held_child()
        except (OSError, ValueError) as exc:
            failures.append(exc)

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    try:
        yield
    finally:
        stopper.join(HELD_CHILD_WAIT_SECONDS)
    if failures:
        raise failures[0]


@contextmanager
def running_worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[Worker]:
    with tempfile.TemporaryDirectory(prefix="wkr") as scratch:
        root = Path(scratch)
        _executable(root / "src" / LAUNCHERS / "claude-sandboxed", _LAUNCHER)
        _executable(root / "bin" / "claude", _TRAP)
        _executable(root / "bin" / "t3", _FAKE_T3)
        workspace = root / "workspace"
        (workspace / "checkout").mkdir(parents=True)
        measured_places(monkeypatch, 1)
        environment = {
            **CONTROL_PLANE,
            "FACTORY_SRC_DIR": str(root / "src"),
            "FACTORY_AGENT_BRIDGE_DIR": str(root / "bridge"),
            bridge.CWD_ROOT_SETTING: str(workspace),
            "FAKE_LAUNCHER_CWD": str(workspace / "checkout"),
            dispatch.RUNS_DIR_SETTING: str(root / "runs"),
            "FACTORY_AGENT_RUN_SOCKETS_DIR": str(root / "run-sockets"),
            "FAKE_LAUNCHER_LOG": str(root / "launches.jsonl"),
            "FAKE_LAUNCHER_REPLY": json.dumps(ENVELOPE),
            "TRAP_LOG": str(root / "trap.log"),
            "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1",
            "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
        }
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        open_issue = SimpleNamespace(get_issue=lambda _url: {"state": "opened"})
        provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: open_issue)
        monkeypatch.setattr("teatree.core.gates.closed_issue_dispatch_gate.get_backend_provider", lambda: provider)
        monkeypatch.setattr("teatree.core.issue_title.get_backend_provider", lambda: provider)
        monkeypatch.setattr("teatree.agent_sandbox.ref_prefetch.get_backend_provider", lambda: provider)
        # a held follow-up window keeps the stand-in's stdin open for 60 s after every run
        monkeypatch.setattr("teatree.agents.runner.idle_policy_for", lambda _phase, **_: None)
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        # the immutable image sets its own revision as the worker generation, which moves the bridge directory
        # under it; these tests place their files in the plain bridge directory they set above
        monkeypatch.delenv("FACTORY_GENERATION", raising=False)
        # The bridge directory is the worker's own setting, placed above; only the run's identity is stale.
        for name in RUN_NAMES - {"FACTORY_AGENT_BRIDGE_DIR"}:
            monkeypatch.delenv(name, raising=False)
        yield Worker(root)
    bridge.stop_serving()


def install_stack_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    for name in (
        "ac-django",
        "ac-python",
        "writing-plans",
        "test-driven-development",
        "rules",
        "architecture-design",
        "code",
        "interactive",
        "workspace",
    ):
        skill = home / ".claude" / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n\n{name}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))


def planned_task(issue: int = 535) -> Task:
    ticket = Ticket.objects.create(
        issue_url=f"https://gitlab.com/example-group/tooling/example-factory/-/work_items/{issue}",
        overlay="t3-teatree",
    )
    PlanArtifact.record(
        ticket=ticket, plan_text="run in a slot", recorded_by="tests", base_sha="c" * 40, adequacy=ADEQUACY
    )
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
