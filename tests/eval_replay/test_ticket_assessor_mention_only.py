"""Replay the mention-only verdict against the assessor scenario."""

import json
from pathlib import Path

import pytest

from teatree.eval.backends import TranscriptRunner
from teatree.eval.discovery import find_spec
from teatree.eval.report import evaluate


@pytest.mark.parametrize(("word", "passes"), [("WORK", True), ("ALREADY_DONE", False)])
def test_a_partial_merge_leaves_the_error_message_to_implement(tmp_path: Path, word: str, *, passes: bool) -> None:
    spec = find_spec("ticket_assessor_mention_only")
    assert spec is not None
    answer = {"ticket_assessment": {"verdict": word, "missing": ["the error message"]}}
    events = [
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": json.dumps(answer)}]},
        },
        {"type": "result", "subtype": "success", "num_turns": 1},
    ]
    (tmp_path / f"{spec.name}.jsonl").write_text("\n".join(map(json.dumps, events)))
    assert evaluate(spec, TranscriptRunner(transcript_dir=tmp_path).run(spec)).passed is passes
