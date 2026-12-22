"""The environment names of a PostgreSQL login have one home: every other module imports them rather than spelling them."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = "teatree/utils/postgres_login.py"
LOGIN_NAMES = frozenset({"POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD"})


def _spelled_by_module() -> dict[str, set[str]]:
    spelled: dict[str, set[str]] = {}
    for path, tree in every_src_module():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value in LOGIN_NAMES:
                spelled.setdefault(path, set()).add(node.value)
    return spelled


def test_the_login_names_are_spelled_only_in_their_home() -> None:
    assert {path: names for path, names in _spelled_by_module().items() if path != HOME} == {}


def test_the_home_spells_every_login_name() -> None:
    assert _spelled_by_module().get(HOME) == LOGIN_NAMES
