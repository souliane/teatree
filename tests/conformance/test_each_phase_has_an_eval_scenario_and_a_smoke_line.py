"""Each phase the ticket FSM records is graded by an eval scenario and checked by a smoke line, or named here."""

from pathlib import Path

from teatree.agents.phase_agent_skills import agent_file_name_for_phase, declared_skills_for_phase
from teatree.core.modelkit.phases import CANONICAL_PHASES, phase_transition
from teatree.eval.discovery import discover_core_specs
from teatree.smoke.smoke_ticket import CHECK_IDS

#: Phases the FSM records outside the smoke ticket's walk from planning to shipping.
NOT_SMOKED = frozenset({"scoping", "retro", "requesting_review"})


def lifecycle_phases() -> list[str]:
    return sorted(phase for phase in CANONICAL_PHASES if phase_transition(phase) and phase not in NOT_SMOKED)


def _catalog_agent_paths() -> set[str]:
    return {spec.agent_path for spec in discover_core_specs()}


def prompts_of(phase: str) -> set[str]:
    phases = lifecycle_phases()
    loaded_by_every_phase = set.intersection(*(set(declared_skills_for_phase(other)) for other in phases))
    own_skills = set(declared_skills_for_phase(phase)) - loaded_by_every_phase
    return {f"agents/{agent_file_name_for_phase(phase)}.md"} | {f"skills/{name}/SKILL.md" for name in own_skills}


def unpaired_phases(agent_paths: set[str], check_ids: tuple[str, ...]) -> dict[str, str]:
    unpaired: dict[str, str] = {}
    for phase in lifecycle_phases():
        if f"phase-{phase}" not in check_ids:
            unpaired[phase] = "no smoke line"
        elif not prompts_of(phase) & agent_paths:
            unpaired[phase] = "no eval scenario"
    return unpaired


def test_every_lifecycle_phase_has_both_an_eval_scenario_and_a_smoke_line() -> None:
    assert lifecycle_phases()
    assert unpaired_phases(_catalog_agent_paths(), CHECK_IDS) == {}


def test_every_exclusion_names_a_phase_the_fsm_records() -> None:
    assert sorted(phase for phase in NOT_SMOKED if not phase_transition(phase)) == []


def test_each_phase_prompt_is_a_shipped_file() -> None:
    root = Path(__file__).resolve().parents[2]
    prompts = [prompt for phase in lifecycle_phases() for prompt in sorted(prompts_of(phase))]
    assert [prompt for prompt in prompts if not (root / prompt).is_file()] == []


def test_a_phase_with_no_scenario_or_no_smoke_line_is_named() -> None:
    without_review = {path for path in _catalog_agent_paths() if path not in prompts_of("reviewing")}
    without_planning_line = tuple(check for check in CHECK_IDS if check != "phase-planning")

    assert unpaired_phases(without_review, CHECK_IDS) == {"reviewing": "no eval scenario"}
    assert unpaired_phases(_catalog_agent_paths(), without_planning_line) == {"planning": "no smoke line"}
