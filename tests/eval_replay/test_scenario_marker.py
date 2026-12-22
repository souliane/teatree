"""Every core scenario replay item carries ``eval_scenario("<its scenario>")``, so the lane keeps the selected ones."""

from pathlib import Path

from _pytest.mark.structures import ParameterSet

from teatree.eval.discovery import discover_core_specs
from teatree.eval.models import EvalSpec
from teatree.quality.affected_tests import SCENARIO_MARKER
from tests.eval_replay import test_scenarios_anti_vacuous as replay


def _replay_rows() -> list[ParameterSet]:
    marks = [*replay.TestScenarioFixtures.pytestmark, *replay.test_noop_transcript_drives_scenario_red.pytestmark]
    return [row for mark in marks if mark.name == "parametrize" for row in mark.args[1]]


def _marker_args(row: ParameterSet) -> list[tuple[object, ...]]:
    return [mark.args for mark in row.marks if mark.name == SCENARIO_MARKER]


def _spec(name: str) -> EvalSpec:
    return EvalSpec(
        name=name, scenario="s", agent_path="skills/alpha/SKILL.md", prompt="p", matchers=(), source_path=Path("x.yaml")
    )


def test_every_core_replay_row_is_marked_with_the_scenario_it_replays() -> None:
    core = {spec.name for spec in discover_core_specs()}
    rows = [row for row in _replay_rows() if row.values[0].name in core]

    assert rows
    assert [row for row in rows if _marker_args(row) != [(row.values[0].name,)]] == []


def test_a_scenario_outside_the_core_catalog_is_not_marked() -> None:
    assert _marker_args(replay.scenario_row(_spec("not_a_core_scenario"))) == []
