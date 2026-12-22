"""What a caller does when the default branch cannot be read is decided in one module; no caller catches that read."""

import ast
from pathlib import Path

import teatree
from tests.conformance._src_tree import python_files

_SRC = Path(teatree.__file__).parent
_HOME = "utils/git_default_branch.py"
_SIMPLE = ast.Return | ast.Assign | ast.AnnAssign | ast.AugAssign | ast.Expr


def _is_default_branch_read(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "default_branch"


def _caught_reads(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Try)
        and node.handlers
        and any(
            isinstance(statement, _SIMPLE) and any(map(_is_default_branch_read, ast.walk(statement)))
            for statement in node.body
        )
        for node in ast.walk(tree)
    )


def test_only_the_default_branch_module_catches_a_default_branch_read() -> None:
    catchers = {
        path.relative_to(_SRC).as_posix()
        for path in python_files(_SRC)
        if _caught_reads(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert catchers == {_HOME}


def test_the_rule_sees_a_planted_copy_whatever_its_handler_returns() -> None:
    planted = {
        "empty": "try:\n    return default_branch(repo)\nexcept RuntimeError:\n    return ''\n",
        "origin main": (
            "try:\n    return f'origin/{default_branch(repo)}'\nexcept RuntimeError:\n    return 'origin/main'\n"
        ),
        "named constant": (
            "try:\n    default = git.default_branch(repo)\nexcept RuntimeError:\n    return _FALLBACK\n"
        ),
        "beside other reads": (
            "try:\n    base = f'origin/{git.default_branch(repo)}'\n    ahead = count(base)\n"
            "except OSError:\n    pass\n"
        ),
    }

    assert all(_caught_reads(ast.parse(source)) for source in planted.values())


def _falls_back_to_local_main(tree: ast.AST) -> bool:
    def reads_or_empty(function: ast.AST) -> bool:
        return any(
            isinstance(node, ast.Call) and getattr(node.func, "id", "") == "default_branch_or_empty"
            for node in ast.walk(function)
        )

    def answers_main(function: ast.AST) -> bool:
        return any(
            isinstance(node, ast.Return | ast.IfExp)
            and any(isinstance(leaf, ast.Constant) and leaf.value == "main" for leaf in ast.walk(node))
            for node in ast.walk(function)
        )

    return any(
        isinstance(node, ast.FunctionDef) and reads_or_empty(node) and answers_main(node) for node in ast.walk(tree)
    )


def test_only_the_default_branch_module_falls_back_to_the_local_main() -> None:
    fallers = {
        path.relative_to(_SRC).as_posix()
        for path in python_files(_SRC)
        if _falls_back_to_local_main(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert fallers <= {_HOME}


def test_the_rule_sees_a_planted_local_main_fallback() -> None:
    planted = (
        "def base(repo):\n"
        "    default = default_branch_or_empty(repo)\n"
        "    return f'origin/{default}' if default else 'main'\n"
    )

    assert _falls_back_to_local_main(ast.parse(planted))
