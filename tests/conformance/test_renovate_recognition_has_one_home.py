"""Whether a merge request is Renovate's is decided in ``core/review/forge_actors.py`` over one shared predicate."""

import ast

from tests.conformance._src_tree import package_modules, walk_nodes

HOME = "core/review/forge_actors.py"
ENTRY_POINT = "is_renovate_mr"
PREDICATE_HOME = "hooks/renovate_branch.py"
PREDICATE = "is_renovate_author_on_its_branch"
PREDICATE_CALLERS = {HOME, "hooks/foreign_mr_cli.py"}
BRANCH_NAMESPACE = "renovate/"
SETTING = "renovate_author_logins"
CALLERS = {
    "loop/persistence_reviewer.py",
    "approvals/colleague_approval.py",
    "merge_gates/own_mr_merge.py",
    "approvals/owner_reviewer.py",
    "merge_gates/renovate_fix.py",
    "approvals/devops_owned.py",
}


def _spells_the_namespace(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and BRANCH_NAMESPACE in node.value.casefold()
        for node in walk_nodes(tree)
    )


def _second_recognitions(modules: dict[str, ast.Module]) -> set[str]:
    return {
        relative for relative, tree in modules.items() if relative != PREDICATE_HOME and _spells_the_namespace(tree)
    }


def _defined(name: str) -> list[str]:
    return [
        relative
        for relative, tree in package_modules().items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]


def test_the_entry_point_and_its_predicate_are_each_defined_once_in_their_home() -> None:
    assert _defined(ENTRY_POINT) == [HOME]
    assert _defined(PREDICATE) == [PREDICATE_HOME]


def test_no_other_module_spells_the_renovate_branch_namespace() -> None:
    assert _second_recognitions(package_modules()) == set()


def test_the_rule_sees_a_second_recognition_beside_the_home() -> None:
    planted = ast.parse("def is_bump(pr):\n    return pr['source_branch'].startswith('renovate/')\n")

    assert _second_recognitions({"example/planted.py": planted}) == {"example/planted.py"}


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def test_the_configured_logins_are_read_only_in_the_home() -> None:
    readers = {
        relative
        for relative, tree in package_modules().items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Attribute) and node.attr == SETTING
    }

    assert readers == {HOME}


def _callers(name: str) -> set[str]:
    return {
        relative
        for relative, tree in package_modules().items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call) and _called_name(node) == name
    }


def test_only_the_known_callers_ask_the_home() -> None:
    assert _callers(ENTRY_POINT) == CALLERS


def test_the_home_and_the_push_guard_share_the_one_predicate() -> None:
    assert _callers(PREDICATE) == PREDICATE_CALLERS
