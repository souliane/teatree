"""The Secret Manager project is read once, by ``secret_project``, and every reader asks it there; unset, it is none."""

import ast
from collections import Counter
from pathlib import Path

import pytest

from teatree.secret_store import factory_secrets
from teatree.secret_store.factory_secrets import GCP_PROJECT_SETTING, secret_project
from tests.conformance._src_tree import modules_without_migrations, walk_nodes

_HOME = Path(factory_secrets.__file__).resolve()
_REPO = _HOME.parents[3]
_SCANNED_ROOTS = ("src", "scripts")
_OWN_NAMES = frozenset({"GCP_PROJECT_SETTING"})
# forwards the variable's name to the credential helper's environment; it looks no project up
_FORWARDS_THE_NAME = "src/teatree/agent_sandbox/git_guard_deployment.py"


def _modules_outside_the_home() -> list[tuple[str, ast.Module]]:
    roots = (_REPO / root for root in _SCANNED_ROOTS)
    return [
        (path.relative_to(_REPO).as_posix(), tree)
        for path, tree in modules_without_migrations(*roots)
        if path.resolve() != _HOME
    ]


def _strings(tree: ast.Module) -> list[str]:
    return [node.value for node in walk_nodes(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _names_an_own_constant(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id in _OWN_NAMES)
        or (isinstance(node, ast.Attribute) and node.attr in _OWN_NAMES)
        or (isinstance(node, ast.alias) and node.name in _OWN_NAMES)
        for node in walk_nodes(tree)
    )


def test_no_module_outside_the_home_names_the_project_setting() -> None:
    naming = [name for name, tree in _modules_outside_the_home() if _names_an_own_constant(tree)]
    assert naming == [], f"the secrets project is read through secret_project(), not here: {naming}"


def test_no_module_outside_the_home_spells_the_setting_to_read_it() -> None:
    allowed = {_FORWARDS_THE_NAME}
    spelling = [
        name
        for name, tree in _modules_outside_the_home()
        if name not in allowed and GCP_PROJECT_SETTING in _strings(tree)
    ]
    assert spelling == [], f"a second reader of {GCP_PROJECT_SETTING}: {spelling}"


def test_the_home_states_the_setting_once_and_reads_it_once() -> None:
    tree = ast.parse(_HOME.read_text(encoding="utf-8"))
    loads = Counter(
        node.id
        for node in walk_nodes(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in _OWN_NAMES
    )
    literals = Counter(_strings(tree))

    assert (loads["GCP_PROJECT_SETTING"], literals[GCP_PROJECT_SETTING]) == (1, 1)


@pytest.mark.parametrize(
    ("configured", "project"),
    [
        (None, ""),
        ("   ", ""),
        (" venue-project ", "venue-project"),
    ],
)
def test_the_venue_names_its_project_and_every_other_reader_gets_it_or_none(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, project: str
) -> None:
    if configured is None:
        monkeypatch.delenv(GCP_PROJECT_SETTING, raising=False)
    else:
        monkeypatch.setenv(GCP_PROJECT_SETTING, configured)

    assert secret_project() == project
