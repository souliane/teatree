"""Grade recorded decisions against independently verified changes through the CLI."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.eval.corpus import corpus_grade_lane, grade_shipped_corpus

_DEFECT = "f1fb347fbf5f41786e5b6f2d6dced5888ef9c7e8"
_CLEAN = "da797c619ebd3f3c8ebe09b70dc1495ad59404f3"


def _decision(head: str, verdict: str, slug: str = "souliane/teatree") -> str:
    return json.dumps({"slug": slug, "reviewed_sha": head, "verdict": verdict})


class TestRecordedReviewDecisions:
    def test_archived_review_pair_agrees_with_the_independent_recovery_probe(self) -> None:
        result = CliRunner().invoke(app, ["eval", "corpus", "review-decisions"])
        assert result.exit_code == 0, result.output
        assert _DEFECT in result.output
        assert _CLEAN in result.output
        assert "2 graded, 0 misses, 0 false alarms, 0 ungraded" in result.output

    def test_full_model_free_lane_reports_review_error_counts(self) -> None:
        assert "2 graded, 0 misses, 0 false alarms, 0 ungraded" in corpus_grade_lane(grade_shipped_corpus()).detail

    @pytest.mark.parametrize(
        ("decisions", "expected"),
        [
            (
                [_decision(_DEFECT, "merge_safe"), _decision(_CLEAN, "hold")],
                "2 graded, 1 miss, 1 false alarm, 0 ungraded",
            ),
            (
                [_decision(_DEFECT, "merge_safe"), _decision(_CLEAN, "merge_safe")],
                "2 graded, 1 miss, 0 false alarms, 0 ungraded",
            ),
            ([_decision(_DEFECT, "hold"), _decision(_CLEAN, "hold")], "2 graded, 0 misses, 1 false alarm, 0 ungraded"),
            (
                [_decision(_DEFECT, "unverified"), _decision(_CLEAN, "hold", "another/repo")],
                "0 graded, 0 misses, 0 false alarms, 2 ungraded",
            ),
            (
                [_decision("a" * 40, "hold"), _decision(_CLEAN, "merge_safe")],
                "1 graded, 0 misses, 0 false alarms, 1 ungraded",
            ),
            ([], "0 graded, 0 misses, 0 false alarms, 2 ungraded"),
        ],
    )
    def test_replays_one_reviewer_at_the_exact_repository_and_head(
        self, tmp_path: Path, decisions: list[str], expected: str
    ) -> None:
        observations = tmp_path / "decisions.jsonl"
        observations.write_text("\n".join(decisions))
        result = CliRunner().invoke(app, ["eval", "corpus", "review-decisions", "--decisions", str(observations)])
        assert result.exit_code == 1, result.output
        assert expected in result.output

    def test_conflicting_decisions_require_separate_runs(self, tmp_path: Path) -> None:
        observations = tmp_path / "decisions.jsonl"
        observations.write_text("\n".join((_decision(_DEFECT, "hold"), _decision(_DEFECT, "merge_safe"))))
        result = CliRunner().invoke(app, ["eval", "corpus", "review-decisions", "--decisions", str(observations)])
        assert result.exit_code == 2, result.output
        assert "duplicate" in result.output.lower()

    def test_default_corpus_grade_includes_the_review_sample(self) -> None:
        result = CliRunner().invoke(app, ["eval", "corpus", "grade"])
        assert result.exit_code == 0, result.output
        assert "review-decisions" in result.output

    def test_empty_labels_cannot_grade_green(self, tmp_path: Path) -> None:
        labels = tmp_path / "labels.jsonl"
        labels.write_text("")
        result = CliRunner().invoke(app, ["eval", "corpus", "review-decisions", "--labels", str(labels)])
        assert result.exit_code == 2, result.output
        assert "clean and defective" in result.output.lower()
