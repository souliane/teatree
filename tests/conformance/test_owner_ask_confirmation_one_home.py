"""One home decides whether an owner ask builds: every worker start path asks it, and a second check turns this red."""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests._factory_owned import instance_sources

SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = "ops/models/owner_ask_confirmation.py"
MAY_NAME_THE_KIND = frozenset({HOME, "ops/models/owner_ask_vocabulary.py"})
CREATES = frozenset({"create", "bulk_create", "get_or_create", "update_or_create"})
HOME_START_DECISIONS = frozenset({"Confirmation", "owner_said_yes_to"})
OWNER_ASK_SOURCES = ("ops/models/owner_ask", "owner_asks/", "ops/management/commands/asks.py")


def _relative(path: Path) -> str:
    return str(path.relative_to(SRC_DIR))


def src_modules() -> Iterator[tuple[Path, ast.Module]]:
    for path in instance_sources():
        yield path, ast.parse(path.read_text(encoding="utf-8"))


def _called_names(node: ast.AST) -> set[str]:
    return {
        call.func.id if isinstance(call.func, ast.Name) else call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name | ast.Attribute)
    }


def _functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]


def _creates_a_task(function: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in CREATES
        and isinstance(call.func.value, ast.Attribute)
        and call.func.value.attr == "objects"
        and isinstance(call.func.value.value, ast.Name)
        and call.func.value.value.id == "Task"
        for call in ast.walk(function)
    )


def _names_the_restatement_kind(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Attribute) and node.attr == "RESTATEMENT")
        or (isinstance(node, ast.Constant) and node.value == "restatement")
        for node in ast.walk(tree)
    )


def _owner_ask_functions() -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    return [
        (_relative(path), function)
        for path, tree in src_modules()
        if _relative(path).startswith(OWNER_ASK_SOURCES)
        for function in _functions(tree)
    ]


def _asks_the_home_before_a_start(function: ast.AST) -> bool:
    return bool(_called_names(function) & HOME_START_DECISIONS)


def test_every_function_that_creates_an_owner_ask_worker_task_asks_the_home() -> None:
    creators = [(module, function.name) for module, function in _owner_ask_functions() if _creates_a_task(function)]
    unasked = [
        (module, function.name)
        for module, function in _owner_ask_functions()
        if _creates_a_task(function) and not _asks_the_home_before_a_start(function)
    ]

    assert ("ops/models/owner_ask_dispatch.py", "_start_worker") in creators
    assert ("ops/models/owner_ask_dispatch.py", "start_filing_worker") in creators
    assert not unasked, f"an owner-ask worker task is created without asking the confirmation home: {unasked}"


def _creator(body: str) -> ast.FunctionDef:
    function = ast.parse(f"def start():\n{body}\n    Task.objects.create(phase='debugging')").body[0]
    assert isinstance(function, ast.FunctionDef)
    return function


def test_a_creator_that_asks_neither_home_decision_is_still_refused() -> None:
    for body in ("    pass", "    is_restatement(version)", "    Confirmation.worker_phase"):
        assert _creates_a_task(_creator(body))
        assert not _asks_the_home_before_a_start(_creator(body)), body


def test_a_creator_asking_either_home_decision_passes() -> None:
    for body in ("    Confirmation(ask).build_refusal", "    owner_said_yes_to(OWNER_MESSAGE_FILING)"):
        assert _asks_the_home_before_a_start(_creator(body)), body


def test_every_function_that_hands_an_ask_to_an_agent_asks_the_home() -> None:
    linkers = [
        (_relative(path), function)
        for path, tree in src_modules()
        for function in _functions(tree)
        if "link_agent" in _called_names(function)
    ]
    unasked = [(module, function.name) for module, function in linkers if "Confirmation" not in _called_names(function)]

    assert [(module, function.name) for module, function in linkers] == [("ops/management/commands/asks.py", "link")]
    assert not unasked, f"an agent is linked to an ask without asking the confirmation home: {unasked}"


def test_a_version_is_put_in_force_only_through_the_home() -> None:
    acceptors = sorted(
        _relative(path)
        for path, tree in src_modules()
        if any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "accept"
            for node in ast.walk(tree)
        )
        and "agent_sandbox" not in path.parts
    )

    assert acceptors == [HOME]


def test_core_asks_the_home_for_the_plan_of_every_owner_ask_row_and_nothing_else_registers_one() -> None:
    registrations = [
        (_relative(path), ast.unparse(call.args[1]), ast.unparse(call.args[2]))
        for path, tree in src_modules()
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and _called_names(call) & {"register_row_plans"} and len(call.args) == 3
        if isinstance(call.func, ast.Name) and call.func.id == "register_row_plans"
    ]
    dispatch = ast.parse((SRC_DIR / "ops/models/owner_ask_dispatch.py").read_text(encoding="utf-8"))
    from_the_home = {
        alias.name
        for node in dispatch.body
        if isinstance(node, ast.ImportFrom) and node.module == "teatree.ops.models.owner_ask_confirmation"
        for alias in node.names
    }

    assert registrations == [("ops/models/owner_ask_dispatch.py", "plan_decided", "plan_remedy")]
    assert {"Confirmation", "plan_decided", "plan_remedy"} <= from_the_home


def test_no_module_but_the_home_and_the_vocabulary_names_the_restatement_kind() -> None:
    offenders = sorted(
        _relative(path)
        for path, tree in src_modules()
        if "migrations" not in path.parts
        and _relative(path) not in MAY_NAME_THE_KIND
        and _names_the_restatement_kind(tree)
    )

    assert not offenders, f"a second module decides what a confirmed reading is: {offenders}"


def test_a_planted_second_check_is_caught() -> None:
    second_check = ast.parse("def builds(ask):\n    return ask.in_force_version().kind == VersionKind.RESTATEMENT\n")
    by_value = ast.parse("def builds(ask):\n    return ask.in_force_version().kind == 'restatement'\n")
    innocent = ast.parse("def builds(ask):\n    return ask.in_force_version().kind == VersionKind.NARROW\n")

    assert _names_the_restatement_kind(second_check)
    assert _names_the_restatement_kind(by_value)
    assert not _names_the_restatement_kind(innocent)


def test_the_start_decision_is_defined_only_in_the_home() -> None:
    homes = sorted(
        _relative(path)
        for path, tree in src_modules()
        for function in _functions(tree)
        if function.name in HOME_START_DECISIONS
    )

    assert homes == [HOME]
