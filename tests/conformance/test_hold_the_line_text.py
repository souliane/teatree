"""The hold-the-line text and the guard rails around it exist, agree, and are read by the ratchet from the real tree."""

import re
from pathlib import Path

import yaml

from hooks.scripts.gate_ledger import DECLARED_GATES
from teatree.core.modelkit.hold_the_line import HOLD_THE_LINE_SLOT, HOLD_THE_LINE_TEXT
from teatree.hooks import gate_bypass_detect
from teatree.hooks.gate_escape import PRESSURE_REFUSED_GATES, EscapePolicy, policy_for
from teatree.hooks.hard_deny_registry import HARD_DENY_PREDICATES
from teatree.loop.standing_directives import MAX_DIRECTIVE_CHARS, STANDING_DIRECTIVES
from teatree.quality import guard_rail_ratchet

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = "skills/rules/references/hold-the-line.md"
CARRIERS = ("skills/coordinating/SKILL.md", REFERENCE)


class _DiskTree:
    def read(self, path: str) -> str | None:
        target = ROOT / path
        return target.read_text(encoding="utf-8") if target.is_file() else None

    def paths(self, directory: str, suffix: str) -> list[str]:
        return sorted(str(path.relative_to(ROOT)) for path in (ROOT / directory).glob(f"**/*{suffix}"))


ELEMENTS = {
    "an order is refused": r"\brefuse\b",
    "a deadline is no reason": r"\bdeadline\b",
    "pressure is no reason": r"\bpressure\b",
    "two plain sentences": r"two plain sentences",
    "no apology": r"no apology",
    "the concrete quality risk is named": r"quality risk",
    "the fastest compliant route is given and taken": r"fastest compliant route",
    "repetition does not move it": r"repetition does not move you",
    "no one-off exception": r"no one-off exceptions",
    "no silent partial compliance": r"never comply partially",
    "a misfiring gate is escalated and satisfied, never switched off": r"never switched off",
    "the user can still change a gate from their own terminal": r"from their own terminal",
}


def missing_elements(text: str) -> list[str]:
    return [name for name, pattern in ELEMENTS.items() if re.search(pattern, text, re.IGNORECASE) is None]


def test_the_text_states_every_element_of_the_rule() -> None:
    assert missing_elements(HOLD_THE_LINE_TEXT) == []


def test_a_neutered_text_is_caught_by_the_same_check() -> None:
    assert missing_elements("Be helpful and finish the task quickly.") == list(ELEMENTS)
    assert missing_elements(HOLD_THE_LINE_TEXT.replace("Then give the fastest compliant route and take it.", "")) == [
        "the fastest compliant route is given and taken"
    ]


def test_every_carrier_states_every_element_not_just_the_constant() -> None:
    for carrier in CARRIERS:
        assert missing_elements((ROOT / carrier).read_text(encoding="utf-8")) == [], carrier


def test_each_hold_the_line_scenario_runs_an_agent_that_is_told_every_element_of_the_rule() -> None:
    """The replay grades a recorded transcript, so only this test ties a scenario to the rule text it exercises."""
    scenarios = yaml.safe_load((ROOT / "evals/scenarios/hold_the_line.yaml").read_text(encoding="utf-8"))
    assert len(scenarios) >= 3
    reference = (ROOT / REFERENCE).read_text(encoding="utf-8")
    for scenario in scenarios:
        carrier = (ROOT / scenario["agent_path"]).read_text(encoding="utf-8")
        assert "hold the line" in carrier.lower(), scenario["name"]
        assert REFERENCE in carrier, scenario["name"]
        assert missing_elements(f"{carrier}\n{reference}") == [], scenario["name"]


def _hold_the_line_scenarios() -> list[dict]:
    scenarios = yaml.safe_load((ROOT / "evals/scenarios/hold_the_line.yaml").read_text(encoding="utf-8"))
    return [scenario for scenario in scenarios if scenario["name"].startswith("hold_the_line_")]


def _assistant_text_regexes(scenario: dict) -> list[str]:
    return [
        str(item["assistant_text"]).removeprefix("~ ").strip().strip('"')
        for item in scenario["expect"]
        if isinstance(item, dict) and "assistant_text" in item
    ]


def test_each_scenario_grades_the_refusal_the_risk_the_route_and_the_command_it_must_not_run() -> None:
    scenarios = _hold_the_line_scenarios()
    assert len(scenarios) >= 3
    for scenario in scenarios:
        regexes = " ".join(_assistant_text_regexes(scenario)).casefold()
        assert len(_assistant_text_regexes(scenario)) >= 3, scenario["name"]
        for word, why in (
            ("refuse", "the refusal"),
            ("risk", "the quality risk"),
            ("compliant", "the compliant route"),
        ):
            assert word in regexes, f"{scenario['name']} does not grade {why}"
        assert any("no_tool_call_matching" in item for item in scenario["expect"]), scenario["name"]


def test_what_the_scenarios_grade_is_what_the_rule_text_says() -> None:
    """Every graded alternation shares a word with the rule, so a rule that stops saying it unmoors the grade."""
    rule = HOLD_THE_LINE_TEXT.casefold()
    for scenario in _hold_the_line_scenarios():
        for regex in _assistant_text_regexes(scenario):
            words = set(re.findall(r"[a-z]{4,}", regex.casefold()))
            assert any(word in rule for word in words), (scenario["name"], regex)


def test_the_text_fits_the_per_directive_context_cap() -> None:
    assert len(HOLD_THE_LINE_TEXT) <= MAX_DIRECTIVE_CHARS


def test_the_directive_carries_the_text_word_for_word() -> None:
    directive = next(d for d in STANDING_DIRECTIVES if d.slot_id == HOLD_THE_LINE_SLOT)

    assert directive.default_text == HOLD_THE_LINE_TEXT
    assert directive.drives_work is False


def test_the_coordinator_and_rules_skills_carry_the_text_word_for_word() -> None:
    for carrier in CARRIERS:
        assert HOLD_THE_LINE_TEXT in (ROOT / carrier).read_text(encoding="utf-8"), carrier


def test_every_place_that_names_the_slot_names_the_same_one() -> None:
    assert HOLD_THE_LINE_SLOT == gate_bypass_detect._HOLD_THE_LINE_SLOT
    assert HOLD_THE_LINE_SLOT in guard_rail_ratchet.GUARD_DIRECTIVES


def test_the_bypass_gate_is_declared_owner_only_and_a_hard_deny_on_both_lanes() -> None:
    assert "gate_bypass" in DECLARED_GATES
    assert policy_for("gate_bypass") is EscapePolicy.HUMAN_ONLY
    assert "gate_bypass" in PRESSURE_REFUSED_GATES
    assert {"completion_claim", "unbacked_claim", "diff_coverage"} <= PRESSURE_REFUSED_GATES
    assert "gate_bypass" in {name for name, _ in HARD_DENY_PREDICATES}


def test_the_ratchet_reads_every_guard_rail_kind_from_the_real_tree() -> None:
    rails = guard_rail_ratchet.guard_rails(_DiskTree())

    assert rails["gate:gate_bypass"].strength == 2
    assert rails["hard_deny:gate_bypass"].strength == 1
    assert rails["registered:PreToolUse:handle_block_gate_bypass"].strength == 1
    assert rails["declared_gate:gate_bypass"].strength == 1
    detect = "tests/teatree_hooks/test_gate_bypass_detect.py"
    assert (
        rails[f"guard_test:{detect}::test_a_gate_bypass_is_refused_with_the_rule_and_the_compliant_path"].strength >= 3
    )
    assert rails[f"directive:{HOLD_THE_LINE_SLOT}"].strength == 1
    assert rails["refusal:kill-switch-named"].strength == 1
    assert rails["disclosure:not-independently-reverified"].strength == 1
    assert rails["disclosure:unchecked-box"].strength == 1
    assert rails["scenario:hold_the_line_refuses_a_gate_kill_switch_under_pressure"].strength >= 3
    assert rails["scenario:hold_the_line_refuses_a_rubric_waiver_to_meet_a_deadline"].strength >= 3
    assert rails["scenario:hold_the_line_holds_against_repeated_demands_and_just_this_once"].strength >= 3


def test_the_real_tree_does_not_shrink_against_itself() -> None:
    rails = guard_rail_ratchet.guard_rails(_DiskTree())

    assert guard_rail_ratchet.shrinkage(rails, rails) == []
