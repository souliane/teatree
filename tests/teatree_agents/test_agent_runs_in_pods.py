"""In a control-plane container an agent runs in a run pod or not at all."""

from pathlib import Path
from unittest.mock import patch

import pytest
import typer
from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.claude_cli_spawn import prepared_spawn
from teatree.agents.harness import PydanticAiHarness, resolve_harness
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.harness_registry import resolve_harness_spec
from teatree.agents.runner import _resolve_backend_or_failure
from teatree.cli.agent import AgentLaunchContext, _launch_agent
from teatree.core.models import ConfigSetting, Session, Task, TaskAttempt, Ticket
from teatree.deploy_roles import ROLE_SETTING, Role
from tests._control_plane import enter_control_plane
from tests._control_store import ControlStore

REFUSED = "would run an agent in this container"


def _task() -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")


@pytest.fixture
def pydantic_by_default(monkeypatch: pytest.MonkeyPatch, control_store: ControlStore) -> None:
    """The configured default harness with no skill route, the path that asks no availability probe."""
    monkeypatch.delenv("T3_AGENT_HARNESS", raising=False)
    monkeypatch.delenv("T3_AGENT_HARNESS_PROVIDER", raising=False)
    control_store.set_settings({"agent_skill_models": {}})
    ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
    ConfigSetting.objects.set_value("agent_harness_provider", "openai_compatible")


@pytest.mark.django_db
@pytest.mark.usefixtures("pydantic_by_default")
class TestATaskRunOnTheInProcessHarness:
    def test_it_is_refused_before_the_harness_opens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        task = _task()

        with patch.object(PydanticAiHarness, "open", side_effect=AssertionError("the harness opened")):
            outcome = _resolve_backend_or_failure(task, phase="coding", skills=[])

        assert isinstance(outcome, TaskAttempt)
        assert REFUSED in outcome.error

    def test_outside_the_control_plane_it_is_built_as_configured(self) -> None:
        assert isinstance(resolve_dispatch_harness(_task(), phase="coding").harness, PydanticAiHarness)

    def test_a_route_is_told_to_move_on_while_a_call_with_no_tools_still_gets_the_harness(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        probe = resolve_harness_spec("pydantic_ai").unavailable_reason

        assert REFUSED in (probe(HarnessBuildContext(task=_task(), phase="coding")) or "")
        assert probe(HarnessBuildContext()) is None
        assert isinstance(resolve_harness(), PydanticAiHarness)


def test_t3_agent_starts_nothing_in_a_control_plane_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    enter_control_plane(monkeypatch)
    launch = AgentLaunchContext(
        task="fix it", project_root=tmp_path, context_lines=[], skills=[], ask_user_which_skill=False
    )

    with patch("os.execvp", side_effect=AssertionError("claude started")), pytest.raises(typer.Exit):
        _launch_agent(runtime="claude-code", launch=launch)

    assert REFUSED in capsys.readouterr().err


@pytest.mark.django_db
@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestAClaudeChild:
    def test_in_the_control_plane_it_is_started_through_the_sandbox(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)

        with prepared_spawn(ClaudeAgentOptions()) as spawned:
            assert str(spawned.cli_path).endswith("/claude-sandboxed")

    def test_in_a_run_pod_it_is_the_child_itself(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(ROLE_SETTING, Role.AGENT_RUN)

        with prepared_spawn(ClaudeAgentOptions()) as spawned:
            assert spawned.cli_path is None
