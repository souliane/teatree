"""Only ``raise_card`` decides that a running task's owner card waits for the coordinator first.

The fence is three facts: the request row carries the held card under ``FENCED_CARD_KEY``, a request that
settled unanswered lifts it, and nobody but ``raise_card`` writes the first or asks the second. A second
module doing either is a second place that can refuse a card, so it fails here.
"""

import ast
from collections.abc import Mapping

from tests.conformance._src_tree import REPO_ROOT, src_modules, walk_nodes

_RAISE_CARD = "src/teatree/core/escalation/raise_card.py"
_ESCALATION = "src/teatree/core/answering/escalation.py"
_KEY_HOMES = frozenset({_RAISE_CARD, _ESCALATION})
_DECIDING_HOMES = frozenset({_RAISE_CARD})
_KEY_NAMES = frozenset({"FENCED_CARD_KEY", "fenced_card"})
_LIFT_NAMES = frozenset({"settled_unanswered", "raise_held_card", "_coordinator_was_down", "coordinator_down"})


def _uses(tree: ast.Module, names: frozenset[str]) -> bool:
    for node in walk_nodes(tree):
        if isinstance(node, ast.Name) and node.id in names:
            return True
        if isinstance(node, ast.Attribute) and node.attr in names:
            return True
        if isinstance(node, ast.alias) and node.name in names:
            return True
        if isinstance(node, ast.keyword) and node.arg in names:
            return True
        if isinstance(node, ast.Constant) and node.value in names:
            return True
    return False


def fence_problems(modules: Mapping[str, ast.Module]) -> list[str]:
    problems = [
        f"{path}: reads or writes the fenced card"
        for path, tree in modules.items()
        if _uses(tree, _KEY_NAMES) and path not in _KEY_HOMES
    ]
    problems += [
        f"{path}: decides when a fenced card is lifted"
        for path, tree in modules.items()
        if _uses(tree, _LIFT_NAMES) and path not in _KEY_HOMES
    ]
    problems += [
        f"{path}: holds a task's card for the coordinator"
        for path, tree in modules.items()
        if path not in _DECIDING_HOMES and _holds_a_card(tree)
    ]
    return problems


def _holds_a_card(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("record_request")
        and any(keyword.arg == "fenced_card" for keyword in node.keywords)
        for node in walk_nodes(tree)
    )


def _real_modules() -> dict[str, ast.Module]:
    return {str(path.relative_to(REPO_ROOT)): tree for path, tree in src_modules()}


def test_the_walk_sees_the_home_so_an_empty_result_is_not_vacuous() -> None:
    modules = _real_modules()

    assert _uses(modules[_RAISE_CARD], _KEY_NAMES)
    assert _holds_a_card(modules[_RAISE_CARD])
    assert _uses(modules[_ESCALATION], _LIFT_NAMES)


def test_no_module_but_raise_card_and_the_escalation_rows_touches_the_fence() -> None:
    assert fence_problems(_real_modules()) == []


def test_a_second_module_reading_the_fenced_card_is_reported() -> None:
    planted = {**_real_modules(), "src/teatree/core/models/task.py": ast.parse("held = row.evidence['fenced_card']")}

    assert fence_problems(planted) == ["src/teatree/core/models/task.py: reads or writes the fenced card"]


def test_a_second_module_asking_whether_the_coordinator_settled_is_reported() -> None:
    source = "from teatree.core.answering.escalation import settled_unanswered\nsettled_unanswered(task, marker)"
    planted = {**_real_modules(), "src/teatree/loop/pr_stall.py": ast.parse(source)}

    assert "src/teatree/loop/pr_stall.py: decides when a fenced card is lifted" in fence_problems(planted)


def test_a_second_module_recording_a_fenced_request_is_reported() -> None:
    planted = {**_real_modules(), "src/teatree/loop/pr_stall.py": ast.parse("record_request(task, fenced_card=held)")}

    assert "src/teatree/loop/pr_stall.py: holds a task's card for the coordinator" in fence_problems(planted)


def test_a_second_module_deciding_that_the_coordinator_was_down_is_reported() -> None:
    source = "from teatree.core.answering.escalation import _coordinator_was_down\n_coordinator_was_down(row)"
    planted = {**_real_modules(), "src/teatree/loop/pr_stall.py": ast.parse(source)}

    assert "src/teatree/loop/pr_stall.py: decides when a fenced card is lifted" in fence_problems(planted)


def test_the_escalation_rows_alone_decide_that_the_coordinator_was_down() -> None:
    modules = _real_modules()

    assert _uses(modules[_ESCALATION], frozenset({"_coordinator_was_down"}))
    assert _uses(modules[_RAISE_CARD], frozenset({"coordinator_down"}))
