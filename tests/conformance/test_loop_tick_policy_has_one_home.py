"""The control-loop table and the deadline-kill wait are each defined once, in ``timer_chains``."""

import ast
from pathlib import Path

from teatree import task_queues
from teatree.loops import timer_chains
from teatree.loops.worker import LoopWorker, WorkerSeams
from tests.conformance._src_tree import iter_all_parsed_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = SRC / "teatree" / "loops" / "timer_chains.py"
_COLLECTIONS = (ast.Set, ast.Tuple, ast.List)


def _modules() -> list[tuple[Path, ast.Module]]:
    return list(iter_all_parsed_modules(SRC))


def _assigned_names(node: ast.AST) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [target.id for target in targets if isinstance(target, ast.Name)]


def test_the_control_loop_table_is_assigned_once() -> None:
    homes = [
        path for path, tree in _modules() for node in walk_nodes(tree) if "CONTROL_LOOP_NAMES" in _assigned_names(node)
    ]
    assert homes == [HOME]


def test_no_other_collection_literal_lists_the_control_loops() -> None:
    copies = []
    for path, tree in _modules():
        for node in walk_nodes(tree):
            if not isinstance(node, _COLLECTIONS):
                continue
            literals = {elt.value for elt in node.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)}
            if len(literals & timer_chains.CONTROL_LOOP_NAMES) >= 3 and literals <= timer_chains.CONTROL_LOOP_NAMES:
                copies.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert copies == [f"{HOME.relative_to(SRC)}:{_table_line()}"]


def _table_line() -> int:
    tree = ast.parse(HOME.read_text(encoding="utf-8"))
    return next(node.value.args[0].lineno for node in walk_nodes(tree) if "CONTROL_LOOP_NAMES" in _assigned_names(node))


def test_only_the_timer_chain_turns_a_deadline_kill_into_a_wait() -> None:
    callers = [
        path
        for path, tree in _modules()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "record_deadline_kill"
    ]
    backoff_constants = [
        path
        for path, tree in _modules()
        for node in walk_nodes(tree)
        if any("BACKOFF" in name and "DEADLINE" in name for name in _assigned_names(node))
    ]
    assert callers == [HOME]
    assert backoff_constants == [HOME]


def test_the_worker_keeps_one_reserved_executor_per_control_loop() -> None:
    seams = WorkerSeams(read_pressure=lambda: None, read_agent_queues=lambda: (), loops_executors=2)
    queues = LoopWorker(seams).loop_queues()
    assert queues.count(task_queues.RESERVED_LOOPS_QUEUE) == len(timer_chains.CONTROL_LOOP_NAMES)
    assert queues.count(task_queues.LOOPS_QUEUE) == 2
