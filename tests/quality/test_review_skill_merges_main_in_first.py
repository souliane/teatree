"""The review skill's self-review step has the author merge main in first, never rebase.

The diff is read from the merge base, so with main merged in nothing main already holds is judged again.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_REVIEW_SKILL = _ROOT / "skills" / "review" / "SKILL.md"

_SELF_REVIEW_RE = re.compile(
    r"^### Self-Review Before Finalization\n(?P<body>.*?)^#{1,4} ",
    re.DOTALL | re.MULTILINE,
)


def _self_review_section() -> str:
    found = _SELF_REVIEW_RE.search(_REVIEW_SKILL.read_text(encoding="utf-8"))
    return found.group("body") if found else ""


def test_the_self_review_section_exists() -> None:
    assert _self_review_section(), "skills/review/SKILL.md no longer has the self-review section"


def test_main_is_merged_in_first_and_never_rebased() -> None:
    section = _self_review_section()

    assert "git merge --no-edit origin/main" in section
    assert "no rebase" in section


def test_no_merge_waits_for_a_conflict_prediction() -> None:
    section = _self_review_section()

    assert "needs no merge" not in section
    assert "predicted conflict" not in section
