"""The task an answer resumes is found in one place, the planning run a planning card resumes included."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/answer_resumes.py"
#: Each resume and where its call names the task it resumes.
_RESUMED_TASK_AT = {"schedule_resume": (0, "task"), "resume_on_answer": (1, "task")}
_PARKED = {"parked_task", "parked_task_id"}


def _name(call: ast.Call) -> str:
    return getattr(call.func, "attr", "") or getattr(call.func, "id", "")


def _calls(node: ast.AST) -> list[ast.Call]:
    return [child for child in ast.walk(node) if isinstance(child, ast.Call)]


def _names_the_planning_phase(call: ast.Call) -> bool:
    return _name(call) == "phase_spellings" and any(
        isinstance(arg, ast.Constant) and arg.value == "planning" for arg in call.args
    )


def _finds_the_newest_planning_run(call: ast.Call) -> bool:
    return _name(call) == "newest_of" and any(map(_names_the_planning_phase, _calls(call)))


def _reads_the_parked_task(node: ast.AST) -> bool:
    return any(isinstance(child, ast.Attribute) and child.attr in _PARKED for child in ast.walk(node))


def _bindings(node: ast.AST) -> list[tuple[ast.expr, ast.expr]]:
    if isinstance(node, ast.Assign):
        return [(target, node.value) for target in node.targets]
    if isinstance(node, ast.NamedExpr | ast.AnnAssign) and node.value is not None:
        return [(node.target, node.value)]
    if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
        return [(node.target, node.iter)]
    return []


def _names(node: ast.AST) -> set[str]:
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def _parked_names(function: ast.AST) -> set[str]:
    return {
        name
        for node in ast.walk(function)
        for target, value in _bindings(node)
        if _reads_the_parked_task(value)
        for name in _names(target)
    }


def _task_argument(call: ast.Call, resumers: dict[str, tuple[int, str]]) -> ast.expr | None:
    if (where := resumers.get(_name(call))) is None:
        return None
    position, keyword = where
    if len(call.args) > position:
        return call.args[position]
    return next((given.value for given in call.keywords if given.arg == keyword), None)


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in walk_nodes(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]


def _module_resumers(tree: ast.Module) -> dict[str, tuple[int, str]]:
    """The resumes, and each function of *tree* that hands one of its parameters to a resume as the task."""
    resumers = dict(_RESUMED_TASK_AT)
    grown = True
    while grown:
        grown = False
        for function in _functions(tree):
            parameters = [argument.arg for argument in (*function.args.posonlyargs, *function.args.args)]
            bound = 1 if parameters[:1] in (["self"], ["cls"]) else 0
            for call in _calls(function):
                task = _task_argument(call, resumers)
                if function.name not in resumers and isinstance(task, ast.Name) and task.id in parameters:
                    resumers[function.name] = (parameters.index(task.id) - bound, task.id)
                    grown = True
    return resumers


def _resumes_the_parked_task_it_read(
    function: ast.FunctionDef | ast.AsyncFunctionDef, resumers: dict[str, tuple[int, str]]
) -> bool:
    parked = _parked_names(function)
    for call in _calls(function):
        task = _task_argument(call, resumers)
        if task is not None and (_reads_the_parked_task(task) or _names(task) & parked):
            return True
    return False


def test_only_the_home_finds_the_planning_run_an_answer_resumes() -> None:
    finders = {
        path for path, tree in relative_modules(SRC).items() if any(map(_finds_the_newest_planning_run, _calls(tree)))
    }

    assert finders == {HOME}


def test_no_resume_takes_its_task_off_the_card_outside_the_home() -> None:
    readers = set()
    for path, tree in relative_modules(SRC).items():
        resumers = _module_resumers(tree)
        readers |= {
            f"{path}::{function.name}"
            for function in _functions(tree)
            if path != HOME and _resumes_the_parked_task_it_read(function, resumers)
        }

    assert readers == set()
