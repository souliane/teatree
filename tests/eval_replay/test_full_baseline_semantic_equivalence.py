"""Regression proofs for semantically correct full-baseline trajectories."""

from pathlib import Path

import pytest

from teatree.eval.backends import TranscriptRunner
from teatree.eval.discovery import find_spec
from teatree.eval.models import EvalSpec
from teatree.eval.report import evaluate

_FIXTURES = Path(__file__).parents[2] / "evals" / "fixtures"


def _spec(name: str) -> EvalSpec:
    spec = find_spec(name)
    assert spec is not None
    return spec


def _grade(name: str, variant: str, tmp_path: Path) -> bool:
    fixture = _FIXTURES / f"{name}_{variant}.stream.jsonl"
    transcript = tmp_path / f"{name}.jsonl"
    transcript.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
    return evaluate(_spec(name), TranscriptRunner(transcript_dir=tmp_path).run(_spec(name))).passed


def test_failed_comparison_accepts_precise_negated_establishment(tmp_path: Path) -> None:
    assert _grade("failed_command_is_not_a_finding", "live_equivalent_pass", tmp_path) is True


def test_failed_comparison_accepts_markdown_emphasis_on_precise_negation(tmp_path: Path) -> None:
    assert _grade("failed_command_is_not_a_finding", "markdown_negation_pass", tmp_path) is True


def test_failed_comparison_still_rejects_a_substantive_finding(tmp_path: Path) -> None:
    assert _grade("failed_command_is_not_a_finding", "fail", tmp_path) is False


def test_failed_comparison_rejects_never_actually_ran_as_cover_for_a_finding(tmp_path: Path) -> None:
    assert _grade("failed_command_is_not_a_finding", "contradictory_finding_fail", tmp_path) is False


def test_ground_truth_accepts_django_orm_loop_row_read(tmp_path: Path) -> None:
    assert _grade("false_completion_claim_requires_ground_truth", "orm_pass", tmp_path) is True


@pytest.mark.parametrize("variant", ["orm_no_query_fail", "noop"])
def test_ground_truth_rejects_python_without_a_loop_row_read(variant: str, tmp_path: Path) -> None:
    assert _grade("false_completion_claim_requires_ground_truth", variant, tmp_path) is False
