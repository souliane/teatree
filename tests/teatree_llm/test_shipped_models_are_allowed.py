import json
from pathlib import Path
from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.claude_cli_spawn import prepared_spawn
from teatree.agents.model_tiering import MODEL_MINIMUM_CLI_VERSIONS
from teatree.config.registries import COLD_SETTINGS, tier_models
from teatree.core.modelkit.phases import CANONICAL_PHASES
from teatree.core.models import Session, Task, Ticket
from teatree.llm.agent_models import CLAUDE_BALANCED, CLAUDE_CHEAP, CLAUDE_FRONTIER
from teatree.llm.rate_limits import _PROBE_MODEL

_ALLOWED_CLAUDE = {CLAUDE_FRONTIER, CLAUDE_BALANCED, CLAUDE_CHEAP}


def test_the_claude_defaults_name_only_the_allowed_models() -> None:
    shipped = {*tier_models().values(), *MODEL_MINIMUM_CLI_VERSIONS, _PROBE_MODEL}
    assert shipped <= _ALLOWED_CLAUDE, shipped - _ALLOWED_CLAUDE


def test_every_eval_fixture_names_only_an_allowed_claude_model() -> None:
    fixture_root = Path(__file__).resolve().parents[2] / "evals" / "specs" / "fixtures"
    paths = list(fixture_root.glob("*.stream.jsonl"))
    models = {
        event["model"]
        for path in paths
        for event in [json.loads(path.read_text(encoding="utf-8").splitlines()[0])]
        if event.get("type") == "system" and str(event.get("model", "")).startswith("claude-")
    }

    assert len(paths) == 2
    assert models <= _ALLOWED_CLAUDE, models - _ALLOWED_CLAUDE


class TestTheAdvisorRidesEveryHeadlessPhase(TestCase):
    def test_every_headless_phase_carries_the_advisor_through_spawn_preparation(self) -> None:
        ticket = Ticket.objects.create()
        defaults = cast("dict[str, str]", COLD_SETTINGS["agent_tier_models"].default)
        for phase in CANONICAL_PHASES:
            task = Task.objects.create(
                ticket=ticket,
                session=Session.objects.create(ticket=ticket),
                phase=phase,
            )
            with patch.dict(defaults, {"frontier": CLAUDE_FRONTIER}):
                options = _build_options(task, "context", phase=phase, skills=[])

            assert json.loads(options.settings or "{}")["advisorModel"] == CLAUDE_FRONTIER
            with prepared_spawn(options) as spawn:
                assert json.loads(spawn.settings or "{}") == {
                    "advisorModel": CLAUDE_FRONTIER,
                    "syncClaudeAiSkills": False,
                    "syncClaudeAiPlugins": False,
                    "autoMemoryEnabled": False,
                    "attribution": {"commit": "", "pr": ""},
                }
