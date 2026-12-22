"""A step that reports itself blocked starts no round of its own: ``blocked()`` is the one place that decides."""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import REPO_ROOT, src_modules

_HOME = "src/teatree/core/models/blocked_step.py"
_STEP = "BlockedStep"
#: The calls that start a round, a retry or a continuation: after reporting a block, only its answer may make them.
_STARTS_WORK = frozenset(
    {
        "address_self_review",
        "create_phase_task",
        "enqueue_phase_task",
        "mint_task",
        "queue_self_review_rework",
        "retest_after_new_head",
        "schedule_card_discussion",
        "schedule_e2e_repair",
        "schedule_planned_work",
        "schedule_resume",
        "schedule_review",
        "schedule_self_review_rework",
        "schedule_shipping",
        "spawn_child_tasks",
    }
)


def _called(node: ast.AST) -> set[str]:
    names = set()
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            func = call.func
            names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names


def _functions() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for path, tree in src_modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                yield path.relative_to(REPO_ROOT).as_posix(), node


def _reporters() -> frozenset[str]:
    """Every function that builds a blocked step: calling one of them is reporting a block."""
    return frozenset(function.name for _, function in _functions() if _STEP in _called(function))


def _blocks(statement: ast.stmt) -> list[list[ast.stmt]]:
    return [block for name in ("body", "orelse", "finalbody") if (block := getattr(statement, name, None))]


def _reports(statement: ast.stmt, reporters: frozenset[str]) -> bool:
    """Whether control can pass *statement* having reported a block: a report in a branch that does not leave."""
    if not _blocks(statement):
        return bool(_called(statement) & reporters)
    return any(
        any(_reports(inner, reporters) for inner in block)
        and not isinstance(block[-1], ast.Return | ast.Raise | ast.Continue | ast.Break)
        for block in _blocks(statement)
    )


def _work_started_after_a_report(body: list[ast.stmt], reporters: frozenset[str]) -> Iterator[tuple[int, str]]:
    for index, statement in enumerate(body):
        for block in _blocks(statement):
            yield from _work_started_after_a_report(block, reporters)
        if _reports(statement, reporters):
            for later in body[index + 1 :]:
                for started in sorted(_called(later) & _STARTS_WORK):
                    yield later.lineno, started


def test_the_blocked_step_and_its_marker_have_one_home() -> None:
    homes = {
        path.relative_to(REPO_ROOT).as_posix()
        for path, tree in src_modules()
        for node in ast.walk(tree)
        if (isinstance(node, ast.ClassDef) and node.name == _STEP)
        or (isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("blocked:"))
    }

    assert homes == {_HOME}


def test_a_step_that_reports_a_block_starts_no_work_after_it() -> None:
    reporters = _reporters()
    offences = [
        f"{path}:{line} {function.name} calls {started} after reporting a block"
        for path, function in _functions()
        if path != _HOME
        for line, started in _work_started_after_a_report(function.body, reporters)
    ]

    assert reporters, "no caller hands a block to the entry point"
    assert offences == []


def _planted(source: str) -> list[tuple[int, str]]:
    function = ast.parse(source).body[0]
    assert isinstance(function, ast.FunctionDef)
    return list(_work_started_after_a_report(function.body, frozenset({"ask_about_the_unmoved_head"})))


def test_the_walk_refuses_a_round_started_after_a_report() -> None:
    same_branch = (
        "def advance(task, ticket):\n"
        "    if stuck(ticket):\n"
        "        ask_about_the_unmoved_head(task)\n"
        "        ticket.address_self_review(parent_task=task)\n"
        "        return False\n"
        "    return True\n"
    )
    falls_through = (
        "def advance(task, ticket):\n"
        "    if stuck(ticket):\n"
        "        ask_about_the_unmoved_head(task)\n"
        "    ticket.address_self_review(parent_task=task)\n"
    )
    leaves = falls_through.replace("(task)\n    ticket", "(task)\n        return False\n    ticket")

    assert _planted(same_branch) == [(4, "address_self_review")]
    assert _planted(falls_through) == [(4, "address_self_review")]
    assert _planted(leaves) == []
