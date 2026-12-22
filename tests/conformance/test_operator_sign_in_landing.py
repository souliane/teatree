import ast
from collections.abc import Iterator
from pathlib import Path

import teatree
from tests.conformance._src_tree import python_files

_SRC = Path(teatree.__file__).parent
_SIGN_IN_SURFACES = ("urls.py", "core/operator_auth", "operators", "cli/admin.py", "cli/login.py")
_LANDING_LITERALS = frozenset({"/admin/", "/dash/", "/dash/board/", "dash:index", "dash:board"})


def _surface_files() -> Iterator[Path]:
    for surface in _SIGN_IN_SURFACES:
        root = _SRC / surface
        yield from python_files(root) if root.is_dir() else (root,)


def test_one_home_names_the_page_a_sign_in_lands_on() -> None:
    named = [
        (str(path.relative_to(_SRC)), node.value)
        for path in _surface_files()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value in _LANDING_LITERALS
    ]
    assert named == [("core/operator_auth/landing.py", "dash:index")]
