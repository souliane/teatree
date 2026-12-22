"""One home for "did this PR's patch change between two heads", and no host gate in front of it.

The decision is :func:`teatree.core.merge.head_carry_over.carry_over_head`; the git facts it rests on
(patch id, the merge replay) live once in :mod:`teatree.core.merge.git_lineage`, which the loop readers and
the pre-PR self-review both reach. A second argv for either, or a host list in front of the decision, is a
second answer that drifts from the first.

Core's other ``merge-tree`` callers (``branch_landed``, ``branch_currency``) answer different
questions, so only ``patch-id`` is pinned to one module; the loop, which reads the forges, may hold neither.
"""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "core/merge/git_lineage.py"
_HOST_GATE = {"SUPPORTED_HOST", "unsupported_host"}
_FROZEN_HISTORY = "/migrations/"


def _list_words(tree: ast.Module) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.List):
            yield from (el.value for el in node.elts if isinstance(el, ast.Constant) and isinstance(el.value, str))


def _spellings(tree: ast.Module) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _modules_with(word: str) -> set[str]:
    return {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if word in set(_list_words(tree))}


class TestOnePatchLineageHome:
    def test_the_patch_id_argv_lives_in_exactly_one_core_module(self) -> None:
        assert _modules_with("patch-id") == {_HOME}

    def test_the_loop_holds_no_lineage_argv(self) -> None:
        outside = {
            module
            for word in ("patch-id", "merge-tree")
            for module in _modules_with(word)
            if module.startswith("loop/")
        }

        assert outside == set()

    def test_no_host_gate_stands_in_front_of_the_decision(self) -> None:
        found = sorted(
            path.relative_to(SRC_DIR).as_posix()
            for path, tree in src_modules()
            if _FROZEN_HISTORY not in path.as_posix() and _HOST_GATE & set(_spellings(tree))
        )

        assert found == []


class TestTheWalkFiresRed:
    def test_a_planted_second_patch_id_argv_is_seen(self) -> None:
        planted = ast.parse('run(["git", "patch-id", "--verbatim"])')

        assert "patch-id" in set(_list_words(planted))

    def test_a_planted_host_gate_is_seen(self) -> None:
        planted = ast.parse('SUPPORTED_HOST = "github"\nreason = "unsupported_host"')

        assert set(_spellings(planted)) >= _HOST_GATE
