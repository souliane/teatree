"""The advisor on the headless Claude child dispatch path is always the frontier tier model."""

import json

from django.test import TestCase

from teatree.agents._runner_env import DispatchCredential
from teatree.agents._runner_options import SpawnOverrides, _build_options
from teatree.agents.claude_cli_spawn import prepared_spawn
from teatree.agents.harness import ClaudeSdkHarness, PydanticAiHarness
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.model_tiering import resolve_tier
from teatree.agents.runner_preparation import Preflight, prepare_run
from teatree.config.registries import tier_models
from teatree.core.models import Session, Task, Ticket
from tests._control_store import bound_control_store


class TestRunnerAdvisorModel(TestCase):
    def _task(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(ticket=ticket, session=session, phase="coding")

    def _options(self, *, harness_name: str = "claude_sdk"):
        return _build_options(
            self._task(),
            "ctx",
            phase="coding",
            skills=[],
            overrides=SpawnOverrides(harness_name=harness_name),
        )

    def test_a_claude_child_spawn_always_carries_the_frontier_tier_model_as_advisor(self) -> None:
        assert json.loads(self._options().settings) == {"advisorModel": resolve_tier("frontier")}

    def test_the_advisor_follows_the_stored_frontier_tier(self) -> None:
        bound_control_store(self).set_setting("agent_tier_models", {"frontier": "claude-sonnet-5-5"})

        assert json.loads(self._options().settings) == {"advisorModel": "claude-sonnet-5-5"}

    def test_no_shipped_tier_and_so_no_advisor_is_a_fable_model(self) -> None:
        advisor = json.loads(self._options().settings)["advisorModel"]

        assert "fable" not in advisor.lower()
        assert not [tier for tier, model in tier_models().items() if "fable" in model.lower()]

    def test_prepared_spawn_twice_keeps_advisor_beside_account_sync_keys(self) -> None:
        options = self._options()
        advisor = resolve_tier("frontier")
        with prepared_spawn(options) as first:
            first_settings = json.loads(first.settings)
            with prepared_spawn(first) as second:
                assert (
                    json.loads(second.settings)
                    == first_settings
                    == {
                        "advisorModel": advisor,
                        "syncClaudeAiSkills": False,
                        "syncClaudeAiPlugins": False,
                        "autoMemoryEnabled": False,
                        "attribution": {"commit": "", "pr": ""},
                    }
                )

    def test_dispatch_passes_selected_harness_to_options(self) -> None:
        for name, harness in (("claude_sdk", ClaudeSdkHarness()), ("pydantic_ai", PydanticAiHarness())):
            with self.subTest(harness_name=name):
                dispatch = DispatchHarness(
                    harness=harness,
                    name=name,
                    provider=None,
                    model="claude-sonnet-4-6",
                    route_candidate_index=None,
                )
                prepared = prepare_run(
                    self._task(),
                    Preflight(stage_skills=[], dispatch=dispatch, skills=[]),
                    phase="coding",
                    handoff=None,
                    credential=DispatchCredential(env={"ANTHROPIC_API_KEY": "key-x"}),
                )
                if name == "claude_sdk":
                    assert json.loads(prepared.options.settings) == {"advisorModel": resolve_tier("frontier")}
                else:
                    assert prepared.options.settings is None

    def test_other_harnesses_do_not_receive_advisor(self) -> None:
        assert self._options(harness_name="pydantic_ai").settings is None
