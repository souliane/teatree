"""An overlay's steps are started in one place, which alone refuses them where runs write the checkouts.

``step_runner`` is that place. A second module that started a step's code itself would decide that again, and could
run it in a control-plane role.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules, walk_nodes

_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME = "teatree/core/provision/step_runner.py"
_STEP_HOOKS = frozenset({"get_provision_steps", "post_db_steps", "pre_run_steps", "cleanup_steps"})
_HOME_ENTRIES = frozenset({"run_provision_steps", "run_overlay_step", "code_steps_refusal"})
#: Modules that ask for an overlay's steps without starting them, and what they do with them instead.
_NOT_STARTING = {
    "teatree/core/provision/provision_postconditions.py": "reads each step's post-condition, starts no step",
}


def _modules() -> dict[str, ast.Module]:
    return relative_modules(_SRC)


def _reads(tree: ast.Module, attribute: str) -> bool:
    return any(isinstance(node, ast.Attribute) and node.attr == attribute for node in walk_nodes(tree))


def _names(tree: ast.Module) -> set[str]:
    return {node.id for node in walk_nodes(tree) if isinstance(node, ast.Name)} | {
        alias.asname or alias.name
        for node in walk_nodes(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }


def _calls_a_step_hook(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _STEP_HOOKS
        for node in walk_nodes(tree)
    )


def test_only_the_home_starts_a_steps_code() -> None:
    assert sorted(name for name, tree in _modules().items() if _reads(tree, "callable")) == [_HOME]


def test_every_module_that_asks_for_an_overlays_steps_starts_them_through_the_home() -> None:
    askers = {name: tree for name, tree in _modules().items() if _calls_a_step_hook(tree)}

    assert sorted(name for name, tree in askers.items() if not _HOME_ENTRIES & _names(tree)) == sorted(_NOT_STARTING)
