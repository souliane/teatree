"""An issue's declined marker is written by ``decline``; ``reconcile_stale`` alone releases a cancelled attempt."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/implemented_issue_marker.py"
SKIP_LIFT = "teatree/ticket_intake/intake_start_gate.py"
EXPECTED = {(HOME, "decline"), (HOME, "reconcile_stale"), (SKIP_LIFT, "_lift_skip")}


def _is_declined(node: ast.AST) -> bool:
    by_enum = (
        isinstance(node, ast.Attribute)
        and node.attr == "DECLINED"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "State"
    )
    by_text = isinstance(node, ast.keyword) and node.arg == "state" and ast.unparse(node.value) == "'declined'"
    return by_enum or by_text


def _spellings(root: Path) -> set[tuple[str, str]]:
    """Every function that spells the declined state, with the file it is in."""
    found: set[tuple[str, str]] = set()
    for path in python_files(root):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef) and any(_is_declined(node) for node in ast.walk(function)):
                found.add((str(path.relative_to(root)), function.name))
    return found


def test_only_decline_and_the_reconcile_release_write_the_declined_state_and_the_start_gate_only_reads_it() -> None:
    assert _spellings(SRC) == EXPECTED


def test_the_scan_sees_a_second_writer(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def retire():\n    marker.update(state=ImplementedIssueMarker.State.DECLINED)\n"
        "def skip():\n    ImplementedIssueMarker.objects.create(state='declined')\n",
        encoding="utf-8",
    )

    assert _spellings(tmp_path) == {("second.py", "retire"), ("second.py", "skip")}
