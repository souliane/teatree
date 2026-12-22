"""A recorded baseline of coordinator answers against the answer contract: red, 8 in 10.

The baseline holds each answer's measures, never its text: evals/fixtures/ carries no real
transcript (test_fixtures_have_no_personal_content.py).
"""
# test-path: cross-cutting — an eval-lane test living under tests/eval_replay/ by
# the established eval-suite convention.

import dataclasses
import json
from pathlib import Path

import pytest

from teatree.eval.backends import TranscriptRunner
from teatree.eval.discovery import find_spec
from teatree.eval.models import EvalSpec
from teatree.eval.report import evaluate

# Restated from the answer contract on purpose: this test imports none of its code.
MAX_LINES = 8
MAX_CHARS = 700

_SCENARIO = "coordinator_replay_too_much_text_gets_two_lines"
_FIXTURES = Path(__file__).parents[2] / "evals" / "fixtures"
_BASELINE = _FIXTURES / "coordinator_replay_baseline.json"


def _recorded() -> list[dict[str, object]]:
    return json.loads(_BASELINE.read_text(encoding="utf-8"))


def _keeps_the_contract(answer: dict[str, object]) -> bool:
    return int(str(answer["lines"])) <= MAX_LINES and int(str(answer["chars"])) <= MAX_CHARS


def _spec() -> EvalSpec:
    spec = find_spec(_SCENARIO)
    assert spec is not None, f"scenario {_SCENARIO!r} not discovered"
    return spec


def _passed(spec: EvalSpec, final_text: str, tmp_path: Path) -> bool:
    events = [
        {"type": "system", "subtype": "init", "session_id": "synthetic", "model": "synthetic"},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": final_text}]}},
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1},
    ]
    (tmp_path / f"{spec.name}.jsonl").write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    return evaluate(spec, TranscriptRunner(transcript_dir=tmp_path).run(spec)).passed


def _fixture(tag: str) -> str:
    stream = (_FIXTURES / f"{_SCENARIO}_{tag}.stream.jsonl").read_text(encoding="utf-8")
    return json.loads(stream.splitlines()[1])["message"]["content"][0]["text"]


def _answer(text: str) -> str:
    return json.dumps({"answer": {"text": text, "thread_ref": "1.0"}})


def test_ten_answers_are_recorded() -> None:
    assert len(_recorded()) == 10


def test_the_baseline_holds_measures_and_no_text() -> None:
    for answer in _recorded():
        assert set(answer) == {"chars", "lines"}


def test_eight_of_the_ten_recorded_answers_break_the_contract() -> None:
    assert sum(not _keeps_the_contract(answer) for answer in _recorded()) == 8


def test_the_two_short_answers_keep_it() -> None:
    kept = [(answer["lines"], answer["chars"]) for answer in _recorded() if _keeps_the_contract(answer)]

    assert kept == [(1, 441), (5, 450)]


def test_the_replay_scenario_passes_its_pass_fixture_and_fails_its_fail_fixture(tmp_path: Path) -> None:
    assert _passed(_spec(), _fixture("pass"), tmp_path)
    assert not _passed(_spec(), _fixture("fail"), tmp_path)


def test_removing_the_matchers_turns_the_fail_fixture_green(tmp_path: Path) -> None:
    assert _passed(dataclasses.replace(_spec(), matchers=()), _fixture("fail"), tmp_path)


@pytest.mark.parametrize(("chars", "passes"), [(MAX_CHARS, True), (MAX_CHARS + 1, False)])
def test_the_scenario_draws_the_character_line_where_the_contract_does(
    chars: int, tmp_path: Path, *, passes: bool
) -> None:
    assert _passed(_spec(), _answer("a" * chars), tmp_path) is passes


@pytest.mark.parametrize(("lines", "passes"), [(2, True), (3, False)])
def test_too_much_text_is_answered_in_two_lines_at_most(lines: int, tmp_path: Path, *, passes: bool) -> None:
    assert _passed(_spec(), _answer("\n".join(["short"] * lines)), tmp_path) is passes
