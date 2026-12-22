import ast
from pathlib import Path

import pytest

from teatree.utils.git_containment import mirror
from tests.conformance._src_tree import relative_modules, walk_nodes

_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME = "teatree/utils/git_containment/mirror.py"
_CREATE_VERBS = frozenset({"init", "clone"})
_BARE_FLAGS = frozenset({"--bare", "--mirror"})
#: Modules that may still make a bare repository, and why it is not a repository copy.
_BARE_MAKERS = {
    "teatree/agent_sandbox/hook_mirrors.py": "the forge's hook repositories a slot's prek reads",
    "teatree/eval/git_fixture.py": "invented origins for an eval scenario",
    "teatree/eval/regression_corpus_fixtures.py": "invented origins for the regression corpus",
    "teatree/eval/ephemeral_checkout.py": "a scratch clone of the source tree for one eval run",
}


def _modules() -> list[tuple[str, ast.Module]]:
    return list(relative_modules(_SRC).items())


def _strings(nodes: list[ast.expr]) -> set[str]:
    return {node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _bare_makes(modules: list[tuple[str, ast.Module]]) -> list[str]:
    found = []
    for name, tree in modules:
        for node in walk_nodes(tree):
            words = (
                _strings(node.elts)
                if isinstance(node, ast.List | ast.Tuple)
                else _strings(node.args)
                if isinstance(node, ast.Call)
                else set()
            )
            if words & _CREATE_VERBS and words & _BARE_FLAGS:
                found.append(f"{name}:{node.lineno}")
    return found


def _copy_spellings(modules: list[tuple[str, ast.Module]]) -> list[str]:
    return [
        f"{name}:{node.lineno}"
        for name, tree in modules
        for node in walk_nodes(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and (node.value == mirror.MIRRORS_DIR or node.value.startswith(mirror.FILLED_REFS))
    ]


def test_a_repository_copy_is_named_and_filled_only_in_its_one_home() -> None:
    assert [spelled for spelled in _copy_spellings(_modules()) if not spelled.startswith(f"{_HOME}:")] == []


def test_a_bare_repository_is_made_only_by_the_copy_home_and_the_named_exemptions() -> None:
    exempt = (_HOME, *_BARE_MAKERS)
    assert [made for made in _bare_makes(_modules()) if not made.startswith(tuple(f"{name}:" for name in exempt))] == []


def test_every_bare_maker_exemption_still_names_a_module_that_makes_one() -> None:
    made = {spot.partition(":")[0] for spot in _bare_makes(_modules())}

    assert {_HOME, *_BARE_MAKERS} <= made


@pytest.mark.parametrize(
    ("source", "bare", "named"),
    [
        ('run(["git", "init", "--bare", path])\n', [1], []),
        ('git(origin, "clone", "--mirror", url, path)\n', [1], []),
        ('INIT = ("init", "--quiet", "--bare")\n', [1], []),
        ('run(["git", "init", path])\n', [], []),
        ('OPTIONS = ("--bare", "--no-pager")\n', [], []),
        (f'ROOT = "{mirror.MIRRORS_DIR}"\n', [], [1]),
        (f'REF = "{mirror.FILLED_REFS}abc"\n', [], [1]),
    ],
    ids=["init-bare", "clone-mirror", "init-tuple", "init-plain", "global-option", "copies-folder", "filled-ref"],
)
def test_the_walk_sees_a_second_bare_maker_or_copy_spelling(source: str, bare: list[int], named: list[int]) -> None:
    modules = [("teatree/stray_for_the_walk.py", ast.parse(source))]

    assert _bare_makes(modules) == [f"teatree/stray_for_the_walk.py:{line}" for line in bare]
    assert _copy_spellings(modules) == [f"teatree/stray_for_the_walk.py:{line}" for line in named]
