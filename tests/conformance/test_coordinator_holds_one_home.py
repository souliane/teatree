"""Whether a run answers an admin, and which tool calls the coordinator holds, are each decided in one module."""

import ast
from pathlib import Path

from teatree.agents.coordinator_tool_limits import IRREVERSIBLE_TOOLS
from teatree.instance_packages import INSTANCE_PACKAGES
from tests.conformance._src_tree import iter_all_parsed_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
ADMIN_HOME = "core/models/asker.py"
HOLD_HOME = "agents/coordinator_tool_limits.py"


def _modules(*roots: str) -> list[tuple[str, ast.Module]]:
    return [
        (path.relative_to(SRC).as_posix(), tree) for root in roots for path, tree in iter_all_parsed_modules(SRC / root)
    ]


def _compares_the_asker_level_to_admin(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    text = ast.unparse(node)
    return "'asker_level'" in text and ("AskerLevel.ADMIN" in text or "'admin'" in text or '"admin"' in text)


def test_only_the_home_compares_a_recorded_asker_level_to_admin() -> None:
    deciding = {
        relative
        for relative, tree in _modules(".")
        if any(_compares_the_asker_level_to_admin(node) for node in walk_nodes(tree))
    }

    assert deciding == {ADMIN_HOME}


def test_only_the_home_names_a_tool_the_coordinator_holds() -> None:
    naming = {
        relative
        for relative, tree in _modules("agents", *INSTANCE_PACKAGES)
        if any(isinstance(node, ast.Constant) and node.value in IRREVERSIBLE_TOOLS for node in walk_nodes(tree))
    }

    assert naming == {HOLD_HOME}
