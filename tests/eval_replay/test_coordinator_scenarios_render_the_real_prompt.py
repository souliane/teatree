"""Each coordinator scenario's prompt carries the coordinating brief as code renders it, so a rule change is graded.

The eval loader imports without Django, so the scenario file holds the rendered brief; this test renders the brief
again with every data read replaced by a slot and fails when a scenario no longer carries a code-owned line.
"""
# test-path: cross-cutting — an eval-lane test living under tests/eval_replay/ by
# the established eval-suite convention.

from unittest.mock import patch

from django.test import TestCase

from teatree.agents import coordinating_phase_block, coordinator_context
from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.agents.coordinator_turn_rules import TURN_RULE_LINES
from teatree.core.models import Session, Task
from teatree.eval.discovery import discover_core_specs
from teatree.eval.models import EvalSpec
from tests.factories import TicketFactory

_SLOT = "\x00"
_SCENARIO_COUNT = 7


def _coordinator_specs() -> list[EvalSpec]:
    return [spec for spec in discover_core_specs() if spec.source_path.name.startswith("coordinator_")]


def _code_owned_blocks() -> list[str]:
    ticket = TicketFactory(overlay="t3-teatree")
    session = Session.objects.create(ticket=ticket, agent_id="coordinating")
    task = Task.objects.create(ticket=ticket, session=session, phase="coordinating", status=Task.Status.CLAIMED)
    task.merge_slack_origin(slack_ts="1.0", channel="D1", asker_level="admin")
    with (
        patch.object(coordinator_context, "guarded_section", return_value=(_SLOT,)),
        patch.object(coordinating_phase_block, "guarded_section", return_value=(_SLOT,)),
    ):
        brief = "\n".join(coordinating_phase_lines(task))
    return [block.strip("\n") for block in brief.split(_SLOT) if block.strip("\n")]


def _missing(prompt: str, blocks: list[str]) -> list[str]:
    missing, position = [], 0
    for block in blocks:
        found = prompt.find(block, position)
        if found < 0:
            missing.append(block)
        else:
            position = found + len(block)
    return missing


class TestEachScenarioCarriesTheBriefCodeRenders(TestCase):
    def test_every_coordinator_scenario_is_checked(self) -> None:
        assert len(_coordinator_specs()) == _SCENARIO_COUNT

    def test_the_brief_has_code_owned_blocks_around_every_data_read(self) -> None:
        blocks = _code_owned_blocks()

        assert "PHASE: coordinating" in blocks[0]
        assert any("\n".join(TURN_RULE_LINES).strip("\n") in block for block in blocks)

    def test_each_scenario_prompt_carries_the_brief_in_the_order_code_renders_it(self) -> None:
        blocks = _code_owned_blocks()

        drifted = {
            spec.name: missing[0][:120] for spec in _coordinator_specs() if (missing := _missing(spec.prompt, blocks))
        }

        assert drifted == {}

    def test_a_rule_line_added_in_code_is_missing_from_every_scenario(self) -> None:
        changed = (*TURN_RULE_LINES, "NEW: a rule written after the scenarios were rendered.")
        with patch.object(coordinator_context, "TURN_RULE_LINES", changed):
            blocks = _code_owned_blocks()

        assert all(_missing(spec.prompt, blocks) for spec in _coordinator_specs())

    def test_no_scenario_states_the_answer_contract_a_second_time(self) -> None:
        assert [spec.name for spec in _coordinator_specs() if spec.prompt.count("700 characters") != 1] == []
