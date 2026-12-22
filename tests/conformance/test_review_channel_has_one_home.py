"""Every review-channel message has one home, ``core/review/review_channel.py``.

The Slack wire runs its check on every post and edit, so no command or agent posts a review reminder by
hand; and the reminder cadence is defined there only, so a second schedule cannot come back.
"""

import ast

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/review/review_channel.py"
WIRE = SRC_DIR / "backends/slack/egress.py"
_WRITES = {"chat.postMessage", "chat.update"}
_CHECKS = {"check_review_channel", "check_wire"}
_CADENCE_NAMES = {
    "reask_gap",
    "reask_exhausted",
    "reminder_schedule",
    "nag_interval",
    "nag_interval_for_attempt",
    "nag_backoff_at_cap",
    "nag_backoff_cap",
    "engineering_nag",
    "devops_nag",
}


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for call in (child for child in ast.walk(node) if isinstance(child, ast.Call)):
        func = call.func
        names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names


def _writes_to_slack(function: ast.FunctionDef) -> bool:
    return any(
        isinstance(call, ast.Call)
        and getattr(call.func, "id", "") == "poster"
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value in _WRITES
        for call in ast.walk(function)
    )


def test_every_slack_post_and_edit_runs_the_review_channel_check() -> None:
    functions = [
        node for node in ast.walk(ast.parse(WIRE.read_text(encoding="utf-8"))) if isinstance(node, ast.FunctionDef)
    ]
    writers = [function for function in functions if _writes_to_slack(function)]

    unchecked = [function.name for function in writers if not _called_names(function) & _CHECKS]

    assert {function.name for function in writers} >= {"publish", "update", "publish_routed"}
    assert unchecked == []


def _defines_cadence(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in _CADENCE_NAMES:
            found.add(node.name)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in _CADENCE_NAMES:
            found.add(node.target.id)
        elif isinstance(node, ast.Assign):
            found.update(t.id for t in node.targets if isinstance(t, ast.Name) and t.id in _CADENCE_NAMES)
    return found


def test_the_reminder_cadence_is_defined_in_the_home_only() -> None:
    definers = {
        str(path.relative_to(SRC_DIR))
        for path in python_files(SRC_DIR)
        if _defines_cadence(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert definers == {HOME}


def test_each_reminder_surface_uses_the_effective_schedule() -> None:
    for consumer in (
        HOME,
        "loop/scanners/review_nag.py",
        "loop/scanners/mr_triage_scan.py",
        "dash/pr_board.py",
    ):
        tree = ast.parse((SRC_DIR / consumer).read_text(encoding="utf-8"))
        assert "reminder_schedule" in _called_names(tree), consumer
        if consumer != HOME:
            assert _called_names(tree).isdisjoint({"fibonacci_step", "reask_gap", "reask_exhausted"}), consumer


def test_each_reminder_surface_reads_open_threads_from_the_review_request_queryset() -> None:
    for consumer, queryset_method in (
        ("loop/scanners/review_nag.py", "open_thread"),
        ("loop/scanners/review_nag_claim.py", "open_thread"),
        ("loop/scanners/mr_triage_scan.py", "open_thread"),
        ("dash/pr_board.py", "open_threads"),
    ):
        tree = ast.parse((SRC_DIR / consumer).read_text(encoding="utf-8"))
        assert queryset_method in _called_names(tree), consumer
