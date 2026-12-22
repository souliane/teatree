"""How often a failure kind is retried is written in the recovery table and read through one function."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/modelkit/task_failure_taxonomy.py"
OTHER_MEANING = {"core/worktree/readiness.py"}
SWEEP = (
    "loop/transient_requeue.py",
    "loop/transient_requeue_halt.py",
    "loop/transient_requeue_disposal.py",
    "loop/transient_requeue_correction.py",
    "core/models/repeat_failure.py",
    "core/models/task_repair_queries.py",
)
_FIRST_COUNT_THAT_IS_A_POLICY = 2


def _modules() -> dict[str, ast.Module]:
    return {path.relative_to(SRC_DIR).as_posix(): tree for path, tree in parsed_modules(SRC_DIR)}


def test_the_bound_of_a_recovery_row_is_read_in_its_home_only() -> None:
    readers = {
        name
        for name, tree in _modules().items()
        if any(isinstance(node, ast.Attribute) and node.attr == "retries" for node in ast.walk(tree))
    }

    assert readers - OTHER_MEANING == {HOME}


def test_the_window_a_repeat_is_counted_over_is_assigned_once() -> None:
    assigning = sorted(
        name
        for name, tree in _modules().items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "FAILURE_REPEAT_WINDOW" for target in node.targets)
    )

    assert assigning == [HOME]


def test_the_sweep_compares_no_attempt_count_with_a_number_of_its_own() -> None:
    modules = _modules()
    literal_counts = sorted(
        f"{name}:{node.lineno}"
        for name in SWEEP
        for node in ast.walk(modules[name])
        if isinstance(node, ast.Compare)
        for operand in (node.left, *node.comparators)
        if isinstance(operand, ast.Constant)
        and type(operand.value) is int
        and operand.value >= _FIRST_COUNT_THAT_IS_A_POLICY
    )

    assert literal_counts == []


def test_only_the_shared_query_limits_repeat_evidence() -> None:
    modules = _modules()
    query_home = "core/models/task_repair_queries.py"
    assert {
        name
        for name, tree in modules.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == "FAILURE_REPEAT_WINDOW"
    } == {query_home}
    assert not any(
        isinstance(node, ast.keyword) and node.arg in {"pk__lte", "ended_at__lte", "ended_at__gte"}
        for node in ast.walk(modules["core/models/repeat_failure.py"])
    )
