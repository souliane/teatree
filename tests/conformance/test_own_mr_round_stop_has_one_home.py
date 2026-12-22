"""When an own merge request gets no more fix rounds, and its one card, is decided in ``own_mr_fix_rounds`` only."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules, walk_nodes

HOME = "loop/own_mr_fix_rounds.py"
THRESHOLD_HOME = "core/models/own_mr_status.py"
ABOUT_HOME = "core/models/question_actions.py"
LIVE_POST_WAITS = "core/review/owner_waits.py"


def _modules_naming(name: str) -> set[str]:
    return {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR)
        for node in walk_nodes(tree)
        if (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.alias) and node.name == name)
    }


def test_only_the_home_reads_the_card_marker_of_the_round_bound() -> None:
    assert _modules_naming("bound_marker") == {HOME}


def test_the_red_tick_fault_threshold_is_read_in_its_home_only() -> None:
    assert _modules_naming("FAULT_AFTER_RED_TICKS") == {THRESHOLD_HOME}


def test_only_the_queryset_spells_which_owner_cards_are_about_a_merge_request() -> None:
    readers = {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR)
        for node in walk_nodes(tree)
        if isinstance(node, ast.keyword) and node.arg == "evidence__about__url"
    }

    assert readers == {ABOUT_HOME}
    assert _modules_naming_attribute("about_merge_request") == {HOME, LIVE_POST_WAITS}


def _modules_naming_attribute(name: str) -> set[str]:
    return {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == name
    }


def test_both_fix_round_paths_start_a_round_through_the_one_gate() -> None:
    assert _modules_naming("start_fix_round") == {"loop/persistence.py", "loop/pr_stall.py"}
    assert _modules_naming("claim_fix_round") == {HOME}


def test_a_fix_round_asks_about_an_older_overlap_only_through_the_gate() -> None:
    assert _modules_naming("overlap_refusal") == {HOME, "core/merge/execution.py", "core/models/fix_round_types.py"}


def test_only_the_gate_marks_a_round_and_only_the_plan_check_and_the_operator_seam_read_the_mark() -> None:
    assert _modules_naming("OWN_MR_FIX_ROUND_MARKER") == {HOME, "core/models/plan_decision.py"}
    assert _modules_naming("opens_an_own_mr_fix_round") == {
        "core/models/plan_decision.py",
        "core/models/task_enqueue.py",
    }
