"""The self-review note is handed to the worker from one place, and the review request and the merge heal it from one.

A new head on an open MR reaches its review through one entry point.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = "core/review/self_review_note.py"
PUSHED_HEAD_HOME = "core/review/pushed_head_look.py"
PUSHED_HEAD_NAMES = frozenset({"look_after_push", "look_at_pushed_head", "look_at_live_head"})
PUSHED_HEAD_CALLERS = {
    ("started_tickets/push_job.py", "look_at_pushed_head"),
    ("loop/domain_ship_jobs.py", "look_at_live_head"),
}
NAMES = frozenset(
    {
        "publish_after_open",
        "publish_self_review_notes",
        "publish_once_committed",
        "queue_unrecorded_note",
        "publish_owed_note",
        "queue_owed_note",
        "_enqueue_publish",
    }
)
EXPECTED_OUTSIDE_HOME = {
    ("core/management/commands/_ensure_pr.py", "publish_after_open"),
    ("loop/scanners/review_ask_gate.py", "queue_unrecorded_note"),
    ("core/review/pushed_head_look.py", "queue_unrecorded_note"),
    ("core/review/owed_note.py", "publish_owed_note"),
    ("core/gates/review_note_gate.py", "queue_owed_note"),
    ("core/model_registries.py", "publish_once_committed"),
    ("core/models/task_phase_disposition.py", "publish_once_committed"),
    ("core/models/ticket_scheduling.py", "publish_once_committed"),
}


def _mentions(node: ast.AST, names: frozenset[str] = NAMES) -> set[str]:
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in names:
            found.add(child.id)
        elif isinstance(child, ast.Attribute) and child.attr in names:
            found.add(child.attr)
        elif isinstance(child, ast.alias) and child.name in names:
            found.add(child.name)
        elif isinstance(child, ast.Constant) and child.value in names:
            found.add(str(child.value))
    return found


def _is_on_commit(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Attribute) and func.attr == "on_commit") or (
        isinstance(func, ast.Name) and func.id == "on_commit"
    )


def _modules() -> dict[str, ast.Module]:
    return relative_modules(SRC)


def test_only_the_home_module_schedules_the_note_after_a_commit() -> None:
    schedulers = {
        name
        for name, tree in _modules().items()
        for node in walk_nodes(tree)
        if _is_on_commit(node) and _mentions(node)
    }

    assert schedulers == {HOME}


def test_every_other_module_reaches_the_note_through_the_home_entry_points() -> None:
    outside = {(name, mention) for name, tree in _modules().items() if name != HOME for mention in _mentions(tree)}

    assert outside == EXPECTED_OUTSIDE_HOME


def test_a_new_head_on_an_open_mr_reaches_its_review_through_one_entry_point() -> None:
    outside = {
        (name, mention)
        for name, tree in _modules().items()
        if name != PUSHED_HEAD_HOME
        for mention in _mentions(tree, PUSHED_HEAD_NAMES)
    }

    assert outside == PUSHED_HEAD_CALLERS
