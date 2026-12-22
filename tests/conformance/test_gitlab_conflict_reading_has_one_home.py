"""Whether a GitLab merge request is conflicted, and which statuses are still unsettled, is read in one module."""

import ast

from teatree.backends.gitlab.merge_rpc import settled_conflict
from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "backends/gitlab/merge_rpc.py"
_UNSETTLED = {"", "checking", "unchecked", "preparing"}


def _lists_the_unsettled_statuses(tree: ast.Module) -> bool:
    sets = (node for node in ast.walk(tree) if isinstance(node, ast.Set))
    return any({item.value for item in found.elts if isinstance(item, ast.Constant)} == _UNSETTLED for found in sets)


def test_the_unsettled_statuses_are_listed_only_in_their_home() -> None:
    sites = sorted(
        path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _lists_the_unsettled_statuses(tree)
    )

    assert sites == [_HOME]


def test_a_settled_conflict_is_one_gitlab_reports_once_it_has_finished_checking() -> None:
    assert settled_conflict({"has_conflicts": True, "detailed_merge_status": "conflict"}) is True
    assert settled_conflict({"has_conflicts": True, "detailed_merge_status": "checking"}) is False
    assert settled_conflict({"has_conflicts": False, "detailed_merge_status": "broken_status"}) is False
    assert settled_conflict({"has_conflicts": False, "detailed_merge_status": "mergeable"}) is False


def test_a_planted_second_list_is_seen() -> None:
    assert _lists_the_unsettled_statuses(ast.parse('X = frozenset({"", "checking", "unchecked", "preparing"})'))
    assert not _lists_the_unsettled_statuses(ast.parse('X = frozenset({"checking", "unchecked"})'))
