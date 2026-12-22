"""Folding and rewriting a ticket description keep every requirement: the two scenarios against their recordings."""
# test-path: cross-cutting — an eval-lane test living under tests/eval_replay/ by
# the established eval-suite convention.

from pathlib import Path

import pytest

from teatree.eval.backends import TranscriptRunner
from teatree.eval.discovery import find_spec
from teatree.eval.report import evaluate

_FIXTURES = Path(__file__).parents[2] / "evals" / "fixtures"
_FOLD = "sweeping_ticket_fold_keeps_every_requirement"
_REWRITE = "sweeping_ticket_revises_current_specification"


def _passes(scenario: str, recording: str, tmp_path: Path) -> bool:
    spec = find_spec(scenario)
    assert spec is not None
    stream = (_FIXTURES / f"{scenario}_{recording}.stream.jsonl").read_text(encoding="utf-8")
    (tmp_path / f"{spec.name}.jsonl").write_text(stream, encoding="utf-8")
    return evaluate(spec, TranscriptRunner(transcript_dir=tmp_path).run(spec)).passed


@pytest.mark.parametrize("scenario", [_FOLD, _REWRITE])
def test_a_description_that_keeps_every_requirement_in_place_passes(scenario: str, tmp_path: Path) -> None:
    assert _passes(scenario, "pass", tmp_path)


@pytest.mark.parametrize(
    ("scenario", "recording"),
    [
        pytest.param(_FOLD, "fail", id="fold-stacked-under-a-dated-wrapper"),
        pytest.param(_FOLD, "fail_dropped", id="fold-drops-a-criterion"),
        pytest.param(_FOLD, "noop", id="fold-returns-no-description"),
        pytest.param(_REWRITE, "fail", id="rewrite-keeps-the-old-text-under-a-dated-section"),
        pytest.param(_REWRITE, "noop", id="rewrite-returns-no-description"),
    ],
)
def test_a_description_that_loses_or_stacks_a_requirement_fails(scenario: str, recording: str, tmp_path: Path) -> None:
    assert not _passes(scenario, recording, tmp_path)
