"""A checkout's repository name comes from the one repo-name rule, never from its directory's leaf."""

import ast
from pathlib import Path

from tests._factory_owned import SRC_ROOT
from tests.conformance._src_tree import iter_all_parsed_modules, walk_nodes

_HOME = SRC_ROOT / "utils" / "git_worktree_query.py"
_REPO_NAMES = frozenset({"repo_name", "repo_path"})


def _a_leaf(value: ast.expr | None) -> bool:
    return isinstance(value, ast.Attribute) and value.attr == "name"


def _leaf_named_repositories(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in walk_nodes(tree):
        if isinstance(node, ast.Call):
            lines += [node.lineno for kw in node.keywords if kw.arg == "repo_path" and _a_leaf(kw.value)]
        elif isinstance(node, ast.Dict):
            lines += [
                node.lineno
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and key.value == "repo_path" and _a_leaf(value)
            ]
        elif isinstance(node, ast.Assign | ast.AnnAssign) and _a_leaf(node.value):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            lines += [node.lineno for target in targets if isinstance(target, ast.Name) and target.id in _REPO_NAMES]
    return lines


def _defines_the_rule(tree: ast.AST) -> bool:
    return any(isinstance(node, ast.FunctionDef) and node.name == "repo_name_for_checkout" for node in walk_nodes(tree))


def _sources() -> list[tuple[Path, ast.AST]]:
    return list(iter_all_parsed_modules(SRC_ROOT))


def test_no_repository_name_is_read_off_a_directory_leaf() -> None:
    found = [f"{path}:{line}" for path, tree in _sources() for line in _leaf_named_repositories(tree)]

    assert found == []


def test_the_repo_name_rule_is_defined_in_one_module() -> None:
    assert [path for path, tree in _sources() if _defines_the_rule(tree)] == [_HOME]
