"""A test or a kit makes a ``<root>/home`` through ``tests/_test_home.py:home_under`` alone.

The root ``isolated_test_process_env`` fixture already makes ``tmp_path/home``; a second plain ``mkdir`` of it raises.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files, walk_nodes

HOME = "tests/_test_home.py"
_TEST_ROOTS = ("tests",)


def _is_a_home_path(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and node.right.value == "home"
    )


def _own_nodes(scope: ast.AST) -> list[ast.AST]:
    """The nodes of *scope*, without the bodies of the functions and classes nested in it."""
    found: list[ast.AST] = []
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        found.append(node)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))
    return found


def _home_names(nodes: list[ast.AST]) -> set[str]:
    names = {
        target.id
        for node in nodes
        if isinstance(node, ast.Assign) and _is_a_home_path(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    return names | {node.target.id for node in nodes if isinstance(node, ast.NamedExpr) and _is_a_home_path(node.value)}


def _makes_a_home(receiver: ast.expr, home_names: set[str]) -> bool:
    return (
        _is_a_home_path(receiver)
        or (isinstance(receiver, ast.NamedExpr) and _is_a_home_path(receiver.value))
        or (isinstance(receiver, ast.Attribute) and receiver.attr == "home")
        or (isinstance(receiver, ast.Name) and receiver.id in home_names)
    )


def _home_mkdirs(tree: ast.Module) -> list[int]:
    lines = []
    for scope in [
        tree,
        *(node for node in walk_nodes(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)),
    ]:
        nodes = _own_nodes(scope)
        home_names = _home_names(nodes)
        lines += [
            node.lineno
            for node in nodes
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "mkdir"
            and _makes_a_home(node.func.value, home_names)
        ]
    return sorted(lines)


def _modules_making_a_home(repo: Path) -> dict[str, list[int]]:
    found = {}
    for root in _TEST_ROOTS:
        for path in python_files(repo / root):
            relative = path.relative_to(repo).as_posix()
            if relative != HOME and (lines := _home_mkdirs(parsed_file(path))):
                found[relative] = lines
    return found


def test_no_test_makes_a_home_but_through_home_under() -> None:
    assert _modules_making_a_home(REPO_ROOT) == {}


def test_each_spelling_of_a_home_mkdir_is_seen_and_other_directories_are_not(tmp_path: Path) -> None:
    spellings = {
        "joined.py": '(tmp_path / "home").mkdir()\n',
        "named.py": 'def kit(root):\n    home = root / "home"\n    home.mkdir(exist_ok=True)\n',
        "walrus.py": '(home := root / "home").mkdir()\n',
        "attribute.py": "def kit(rig):\n    rig.home.mkdir()\n",
        "other_directory.py": 'def kit(root):\n    home = root / "workdir"\n    home.mkdir()\n',
        "parameter.py": 'def kit(home):\n    home.mkdir()\n\ndef caller(root):\n    home = root / "home"\n',
        "through_the_home.py": "def kit(root):\n    home = home_under(root)\n    (home / '.ssh').mkdir()\n",
    }
    (tmp_path / "tests").mkdir()
    for name, source in spellings.items():
        (tmp_path / "tests" / name).write_text(source, encoding="utf-8")

    assert set(_modules_making_a_home(tmp_path)) == {
        "tests/joined.py",
        "tests/named.py",
        "tests/walrus.py",
        "tests/attribute.py",
    }
