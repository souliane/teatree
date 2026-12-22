"""The config files prek reads have one home: every other module imports their names rather than spelling them."""

import ast
from functools import cache

import pytest

from teatree.utils.prek_config import PREK_CONFIG_NAMES
from tests.conformance._src_tree import REPO_ROOT, defines, every_src_module, relative_modules

HOME = "teatree/utils/prek_config.py"


@cache
def _modules() -> dict[str, ast.Module]:
    return {
        **dict(every_src_module()),
        **{f"scripts/{relative}": tree for relative, tree in relative_modules(REPO_ROOT / "scripts").items()},
    }


def test_the_names_prek_reads_are_spelled_only_in_their_home() -> None:
    spelled = {
        f"{path}:{node.lineno}"
        for path, tree in _modules().items()
        if path != HOME
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in PREK_CONFIG_NAMES
    }

    assert spelled == set()


def test_the_hook_config_parser_is_defined_in_the_config_home() -> None:
    assert [path for path, tree in _modules().items() if defines(tree, "parsed_config")] == [HOME]


@pytest.mark.parametrize(
    ("module", "reader", "helper"),
    [
        ("teatree/agent_sandbox/hook_mirrors.py", "_pinned", "parsed_config"),
        ("teatree/cli/verify_gates.py", "_declared_manual_hooks", "parsed_config"),
        ("teatree/cli/verify_gates.py", "_prek_config", "root_config"),
        ("teatree/core/management/commands/worktree.py", "_hook_config_check", "parsed_config"),
        ("teatree/core/prek_hook.py", "_installable_hook_types", "parsed_config"),
        ("scripts/ci/regenerate_docs.py", "generators", "parsed_config"),
        ("scripts/ci/regenerate_docs.py", "generators", "root_config"),
    ],
)
def test_hook_config_readers_use_the_shared_helpers(module: str, reader: str, helper: str) -> None:
    tree = _modules()[module]
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "teatree.utils.prek_config"
        and any(alias.name == helper for alias in node.names)
        for node in tree.body
    )
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == reader)
    assert any(isinstance(node, ast.Call) and ast.unparse(node.func) == helper for node in ast.walk(function))
