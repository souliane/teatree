"""A pipeline that names no merge request is mapped to the own merge request of its branch in one place."""

import ast

from tests.conformance._src_tree import REPO_ROOT, python_files

_SRC = REPO_ROOT / "src"
_CALLER = "teatree/loop/incoming_event_handling.py"


def calls_branch_lookup(source: str) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == "own_live_for_branch" for node in ast.walk(ast.parse(source))
    )


def test_only_the_own_mr_pipeline_reaction_maps_a_branch_to_its_merge_request() -> None:
    callers = {
        path.relative_to(_SRC).as_posix()
        for path in python_files(_SRC)
        if calls_branch_lookup(path.read_text(encoding="utf-8"))
    }

    assert callers == {_CALLER}


def test_the_pin_sees_a_second_caller() -> None:
    assert calls_branch_lookup("PullRequest.objects.own_live_for_branch(slug='a', branch='b')")
