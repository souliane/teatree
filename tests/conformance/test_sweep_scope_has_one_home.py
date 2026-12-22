"""The backlog sweep reads the explicit sweep action from the repository table."""

import ast

import pytest

from tests.conformance._src_tree import every_src_module

READERS = {
    "teatree/config/repos_row.py",
    "teatree/core/issue_writes/sweep_attribution.py",
    "teatree/loop/scanner_factories.py",
    "teatree/loop/scanners/backlog_sweep.py",
    "teatree/loop/scanners/triage_cards.py",
}
FACTORY_OWN = frozenset({"factory_own", "factory_own_paths", "factory_own_project_paths"})
FACTORY_REPOSITORY = frozenset({"factory_repo", "factory_project", "factory_repo_row"})
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _names(node: ast.AST) -> set[str]:
    spelled = set()
    for child in ast.walk(node):
        for field in ("attr", "id", "name", "arg"):
            value = getattr(child, field, None)
            if isinstance(value, str):
                spelled.add(value)
    return spelled


def _composers(tree: ast.Module) -> set[str]:
    scopes: list[tuple[str, ast.AST]] = [
        (node.name, node) for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    scopes.append(("<module>", ast.Module([s for s in tree.body if not isinstance(s, _DEFINITIONS)], [])))
    return {name for name, scope in scopes if FACTORY_OWN & _names(scope) and FACTORY_REPOSITORY & _names(scope)}


def test_no_reader_infers_sweep_permission_from_ownership() -> None:
    composers = {(path, name) for path, tree in every_src_module() for name in _composers(tree)}

    assert composers == set()


def test_every_reader_reads_the_home() -> None:
    readers = {path for path, tree in every_src_module() if {"SWEEP_ISSUES"} & _names(tree)}

    assert readers == READERS


@pytest.mark.parametrize(
    "second",
    [
        "def scope(row):\n    return {r.path for r in row.repositories if r.factory_own or r.name == row.factory_repo}",
        (
            "class Repos:\n    @property\n    def sweep_scope(self):\n"
            "        return self.row.factory_own_paths | {canonical_project_path(self.factory_project)}"
        ),
    ],
)
def test_a_second_composition_is_seen(second: str) -> None:
    assert _composers(ast.parse(second))


def test_separate_views_of_the_two_are_not_a_composition() -> None:
    views = (
        "class Repos:\n    @property\n    def own(self):\n        return self.row.factory_own_paths\n"
        "    @property\n    def factory(self):\n        return self.factory_repo\n"
    )

    assert not _composers(ast.parse(views))
