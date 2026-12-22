"""A report of a review states what the server did on the merge request before the run's own words."""

import datetime as dt
import re
from pathlib import Path
from unittest.mock import patch

from teatree.core.review.mr_outcome import (
    MR_OUTCOME_KEY,
    ApprovalState,
    PublicationState,
    attempt_summary,
    outcome_record,
    server_facts,
    stamp,
)

_SRC = Path(__file__).resolve().parents[3] / "src" / "teatree"
_SUMMARY_READ = re.compile(r"""get\(\s*["']summary["']|\[\s*["']summary["']\s*\]""")
_RECORDED_AT = dt.datetime(2026, 12, 10, 9, 41, 7, tzinfo=dt.UTC)


def _recorded() -> dict[str, object]:
    result: dict[str, object] = {"summary": "Clean review, approving."}
    with patch("django.utils.timezone.now", return_value=_RECORDED_AT):
        stamp(result, "findings", outcome_record(PublicationState.NONE, "the verdict holds no blocking finding"))
        stamp(result, "nits", outcome_record(PublicationState.POSTED))
        stamp(result, "approval", outcome_record(ApprovalState.REFUSED, "the merge request is not open"))
    return result


def test_the_parts_are_stamped_beside_each_other() -> None:
    assert set(_recorded()[MR_OUTCOME_KEY]) == {"findings", "nits", "approval"}


def test_each_part_records_when_it_was_recorded() -> None:
    parts = _recorded()[MR_OUTCOME_KEY]

    assert {part: record["recorded_at"] for part, record in parts.items()} == dict.fromkeys(
        ("findings", "nits", "approval"), _RECORDED_AT.isoformat()
    )


def test_the_facts_name_when_they_were_recorded_then_each_part_with_its_reason() -> None:
    assert server_facts(_recorded()) == (
        "as recorded 2026-12-10 09:41 UTC: findings none (the verdict holds no blocking finding); nits posted; "
        "approval refused (the merge request is not open)"
    )


def test_facts_recorded_before_their_time_was_kept_name_no_time() -> None:
    result = {MR_OUTCOME_KEY: {"approval": {"state": "landed", "reason": "approved"}}}

    assert server_facts(result) == "approval landed (approved)"


def test_a_report_shows_the_facts_before_the_runs_own_summary() -> None:
    summary = attempt_summary(_recorded())

    assert summary.startswith("as recorded 2026-12-10 09:41 UTC: findings none")
    assert summary.endswith("Clean review, approving.")


def test_a_result_with_no_recorded_outcome_shows_the_summary_alone() -> None:
    assert attempt_summary({"summary": "Planned."}) == "Planned."
    assert attempt_summary(None) == ""


def test_the_dashboard_reads_an_attempt_only_through_the_one_summary() -> None:
    readers = [*(_SRC / "core" / "selectors").rglob("*.py"), *(_SRC / "dash").rglob("*.py")]

    assert [str(path) for path in readers if _SUMMARY_READ.search(path.read_text(encoding="utf-8"))] == []
