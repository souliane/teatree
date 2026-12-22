"""Only the two loop wake tasks and the worker approval, which must start before its deadline, carry a job priority."""

import ast

from tests.conformance._src_tree import REPO_ROOT, python_files

SRC_ROOT = REPO_ROOT / "src"
JOB_CALLS = frozenset({"task", "using"})
PRIORITY_SITES = frozenset(
    {
        "teatree/approvals/github_operator_approval.py:_worker_approval:CHEAP_TASK_QUEUE",
        "teatree/loops/incoming_event_wake.py:wake_incoming_event:LOOPS_QUEUE",
        "teatree/loops/timer_reconciler.py:wake_slack_answer:LOOPS_QUEUE",
    }
)

type Function = ast.FunctionDef | ast.AsyncFunctionDef


def _called_name(node: ast.Call) -> str | None:
    return node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)


def _start(function: Function) -> int:
    return min([function.lineno, *(decorator.lineno for decorator in function.decorator_list)])


def _owner(functions: list[Function], line: int) -> str:
    enclosing = [function for function in functions if _start(function) <= line <= (function.end_lineno or line)]
    return max(enclosing, key=_start).name if enclosing else "<module>"


def _queue_of(call: ast.Call) -> str | None:
    return next((ast.unparse(keyword.value) for keyword in call.keywords if keyword.arg == "queue_name"), None)


def _priority_sites(tree: ast.Module) -> list[tuple[str, int, str | None]]:
    """``(enclosing function, line, queue)`` of every ``priority`` keyword on a job definition or a ``using`` call."""
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    sites = [
        (keyword.value.lineno, _queue_of(node))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _called_name(node) in JOB_CALLS
        for keyword in node.keywords
        if keyword.arg == "priority"
    ]
    return sorted((_owner(functions, line), line, queue) for line, queue in sites)


def test_only_the_loop_wakes_and_the_worker_approval_carry_a_job_priority() -> None:
    found = {
        f"{path.relative_to(SRC_ROOT).as_posix()}:{owner}:{queue}"
        for path in python_files(SRC_ROOT)
        if "priority" in (source := path.read_text(encoding="utf-8"))
        for owner, _, queue in _priority_sites(ast.parse(source, filename=str(path)))
    }

    assert found == PRIORITY_SITES


def test_the_pin_sees_a_priority_whatever_form_its_value_takes() -> None:
    planted = ast.parse(
        "rank = rank_of(task)\n"
        "def enqueue_execution(pk):\n"
        "    job.using(queue_name='default', priority=rank).enqueue(pk)\n"
        "@task(queue_name=LOOPS_QUEUE, priority=WAKE_PRIORITY)\n"
        "def wake_slack_answer():\n"
        "    pass\n"
        "run.enqueue(text, priority='asap')\n"
        "card(priority=str(item))\n"
    )

    assert _priority_sites(planted) == [("enqueue_execution", 3, "'default'"), ("wake_slack_answer", 4, "LOOPS_QUEUE")]
