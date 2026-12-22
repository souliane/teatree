"""The work-state loop scanner and its status-line routes are gone; ``workspace doctor`` runs the checks on demand."""

import re
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT
from tests.conformance.test_no_stale_compaction_references import stale_references

_REMOVED = re.compile(
    r"\b(?:WorkStateScanner|reconcile_work_state_all)\b|\bworkstate\.|scanners[./]work_state\b|[\"']work_state[\"']"
)
_THIS_FILE = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()


def _references(root: Path) -> list[str]:
    return [hit for hit in stale_references(root, removed=_REMOVED) if not hit.startswith(f"{_THIS_FILE}:")]


def test_no_source_doc_skill_or_test_names_the_removed_scanner() -> None:
    assert _references(REPO_ROOT) == []


def test_the_scan_finds_each_planted_form_of_the_removed_scanner(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    planted = (
        "from teatree.loop.scanners.work_state import WorkStateScanner",
        'name: str = "work_state"',
        '"workstate.drift": "action_needed",',
        "drifts = reconcile_work_state_all()",
    )
    (tmp_path / "src" / "back.py").write_text("\n".join(planted) + "\n", encoding="utf-8")
    (tmp_path / "src" / "kept.py").write_text("_WORK_STATE_ORDER = ()\nscope = WorkStateScope.per_ticket()\n", "utf-8")

    (tmp_path / "tests" / "test_back.py").write_text("reconcile.reconcile_work_state_all()\n", encoding="utf-8")

    assert _references(tmp_path) == [
        *(f"src/back.py:{number}: {line}" for number, line in enumerate(planted, start=1)),
        "tests/test_back.py:1: reconcile.reconcile_work_state_all()",
    ]
