import json
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.harness import ClaudeSdkHarness, HarnessSession
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.one_shot import OneShotSpec, run_one_shot
from teatree.agents.runner import run_agent
from teatree.core.models import PlanArtifact, Session, Task, Ticket
from teatree.core.models.types import AdequacySection, PlanAdequacy
from tests._fake_claude_cli_kit import harness_spawning, installed_fake_claude_cli

_THREE_MIB = 3 * 1024 * 1024
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="raise the SDK message buffer"),
    integration_seams=AdequacySection(none_reason="the attempt is driven through its public entry point"),
    edge_cases=AdequacySection(none_reason="one tool result is the whole scenario"),
    test_strategy=AdequacySection(content="this test"),
    acceptance_criteria=AdequacySection(none_reason="the ticket states the acceptance in prose"),
)
_ENVELOPE = {"summary": "read the whole tool result", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
_ENVELOPE_TEXT = json.dumps(json.dumps(_ENVELOPE))

_FAKE_CLAUDE_CLI = f"""
import json
import sys


def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


def assistant(block):
    return {{"type": "assistant", "session_id": "s", "message": {{"role": "assistant", "model": "m", "content": [block]}}}}


for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        reply = {{"subtype": "success", "request_id": message["request_id"], "response": {{}}}}
        emit({{"type": "control_response", "response": reply}})
    elif message["type"] == "user":
        emit(assistant({{"type": "tool_use", "id": "read-1", "name": "Read", "input": {{}}}}))
        tool_result = {{"type": "tool_result", "tool_use_id": "read-1", "content": "x" * {_THREE_MIB}}}
        emit({{"type": "user", "session_id": "s", "message": {{"role": "user", "content": [tool_result]}}}})
        emit(assistant({{"type": "text", "text": {_ENVELOPE_TEXT}}}))
        emit({{"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False,
              "num_turns": 1, "session_id": "s", "total_cost_usd": 0.0, "usage": {{}}, "result": {_ENVELOPE_TEXT}}})
"""


@pytest.fixture
def fake_claude_cli(tmp_path: Path) -> Iterator[Path]:
    with installed_fake_claude_cli(tmp_path, _FAKE_CLAUDE_CLI) as cli:
        yield cli


@dataclass(frozen=True, slots=True)
class FakeCliHarness:
    cli_path: Path
    capabilities: ClassVar[HarnessCapabilities] = ClaudeSdkHarness.capabilities

    def open(self, options: ClaudeAgentOptions) -> AbstractAsyncContextManager[HarnessSession]:
        return ClaudeSdkHarness.open(replace(options, cli_path=self.cli_path))


@pytest.fixture
def through_fake_cli(fake_claude_cli: Path) -> Iterator[None]:
    with harness_spawning(fake_claude_cli):
        yield


@pytest.fixture
def stack_skills_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


@pytest.mark.django_db
class TestAToolResultAboveTheSdkDefaultMessageBuffer:
    @pytest.mark.usefixtures("through_fake_cli", "stack_skills_installed", "cold_config_store")
    def test_a_dispatched_attempt_completes_instead_of_crashing(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/392",
            overlay="t3-teatree",
        )
        PlanArtifact.record(
            ticket=ticket,
            plan_text="raise the message buffer",
            recorded_by="tests",
            base_sha="c" * 40,
            adequacy=_ADEQUACY,
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0, attempt.error
        assert attempt.result["summary"] == _ENVELOPE["summary"]

    def test_a_one_shot_turn_returns_its_answer(self, fake_claude_cli: Path) -> None:
        spec = OneShotSpec(system_prompt="read it", timeout_seconds=60)

        answer = run_one_shot("read it", spec, harness=FakeCliHarness(fake_claude_cli))

        assert answer is not None
        assert json.loads(answer) == _ENVELOPE
