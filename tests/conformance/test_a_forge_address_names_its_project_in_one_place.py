"""The project a forge address names is read in one place, ``ForgeAddress.project``."""

import ast

from tests.conformance._src_tree import package_modules

_HOME = "utils/git_forge.py"


def _reads_the_project_after_the_host(node: ast.AST) -> bool:
    split = node.value if isinstance(node, ast.Subscript) else None
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == 2
        and isinstance(split, ast.Call)
        and isinstance(split.func, ast.Attribute)
        and split.func.attr == "partition"
        and isinstance(split.func.value, ast.Attribute)
        and split.func.value.attr == "name"
        and [arg.value for arg in split.args if isinstance(arg, ast.Constant)] == ["/"]
    )


def test_only_the_address_itself_reads_its_project_from_its_name() -> None:
    readers = {
        path for path, tree in package_modules().items() if any(map(_reads_the_project_after_the_host, ast.walk(tree)))
    }

    assert readers == {_HOME}
