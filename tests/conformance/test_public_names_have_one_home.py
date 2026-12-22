"""A public name the tree once defined in two places is defined in exactly one module: its home."""

import ast
from pathlib import Path

import pytest

from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"

HOMES = {
    "rewrite_url_host": "teatree/utils/django_db/helpers.py",
    "is_owner_stop_refusal": "teatree/agents/envelope_refusal.py",
    "ticket_title": "teatree/core/models/owner_card_subject.py",
    "IssueUnreadableError": "teatree/core/gates/issue_coverage.py",
    "PerHeadClaim": "teatree/core/models/per_head_claim.py",
    "EMPTY_EXTRAS_CONTEXT": "teatree/core/e2e_scenario.py",
    "reviewer_tickets": "teatree/core/models/ticket_review_admission.py",
    "reviewer_tickets_by_ref": "teatree/core/models/ticket_review_admission.py",
}
GONE = ("_EMPTY_EXTRAS_CONTEXT",)


def _defines(node: ast.stmt, name: str) -> bool:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return node.name == name
    return isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)


def _modules_defining(root: Path, name: str) -> list[str]:
    defining = []
    for path in python_files(root):
        tree = parsed_file(path)
        if any(_defines(node, name) for node in tree.body):
            defining.append(path.relative_to(root).as_posix())
    return defining


@pytest.mark.parametrize(("name", "home"), sorted(HOMES.items()))
def test_the_name_is_defined_in_its_home_alone(name: str, home: str) -> None:
    assert _modules_defining(SRC, name) == [home]


@pytest.mark.parametrize("name", GONE)
def test_the_retired_copy_is_defined_nowhere(name: str) -> None:
    assert _modules_defining(SRC, name) == []


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "home.py").write_text("def ticket_title(ticket):\n    return ''\n", encoding="utf-8")
    (tmp_path / "copy.py").write_text("class ticket_title:\n    pass\n", encoding="utf-8")
    (tmp_path / "assigned.py").write_text("ticket_title = None\n", encoding="utf-8")
    (tmp_path / "method_only.py").write_text(
        "class C:\n    def ticket_title(self):\n        return ''\n", encoding="utf-8"
    )

    assert _modules_defining(tmp_path, "ticket_title") == ["assigned.py", "copy.py", "home.py"]
