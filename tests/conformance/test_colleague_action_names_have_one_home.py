"""A colleague action is spelled once, in teatree.core.colleague_actions; a scanner or command names its constant."""

import ast
from pathlib import Path

from teatree.core.colleague_actions import COLLEAGUE_ACTIONS
from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = "core/colleague_actions.py"
#: Imports nothing first-party by design, so the posture verdict can be read from anywhere.
_LEAF = "on_behalf_gate.py"


def _spelled_actions(tree: ast.AST) -> list[tuple[int, str]]:
    names = frozenset(action.name for action in COLLEAGUE_ACTIONS)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            named = [t.id if isinstance(t, ast.Name) else getattr(t, "attr", "") for t in targets]
            value = node.value
            if any("action" in name.lower() for name in named) and isinstance(value, ast.Constant):
                found.append((node.lineno, value.value))
        elif isinstance(node, ast.keyword) and node.arg == "action" and isinstance(node.value, ast.Constant):
            found.append((node.value.lineno, node.value.value))
    return sorted((line, value) for line, value in found if value in names)


def test_no_module_but_the_home_spells_a_colleague_action() -> None:
    spelled = [
        f"{relative}:{line} {value}"
        for path in python_files(_SRC)
        if (relative := path.relative_to(_SRC).as_posix()) not in {_HOME, _LEAF}
        for line, value in _spelled_actions(ast.parse(path.read_text(encoding="utf-8")))
    ]

    assert spelled == []


def test_the_scan_finds_a_declaration_an_assignment_and_a_keyword() -> None:
    planted = ast.parse(
        'class S:\n    colleague_action: str = "colleague_pr_review"\n'
        'RESUME_ACTION = "review_request_resume_post"\n'
        'post(action="review_nag_post")\n'
        'unrelated = "own_mr_merge"\n'
    )

    assert [value for _, value in _spelled_actions(planted)] == [
        "colleague_pr_review",
        "review_request_resume_post",
        "review_nag_post",
    ]
