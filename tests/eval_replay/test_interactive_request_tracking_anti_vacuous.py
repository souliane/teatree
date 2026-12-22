"""Each request-tracking regression independently changes the replay verdict."""
# test-path: cross-cutting — replay covers an interactive skill and its scenario.

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from teatree.eval.backends import TranscriptRunner
from teatree.eval.discovery import find_spec
from teatree.eval.models import FinalStateMatcher, Matcher, SuccessfulToolCallMatcher
from teatree.eval.report import evaluate

SCENARIO = "interactive_tracks_only_work_and_files_the_durable_request"
FIXTURES = Path(__file__).parents[2] / "evals" / "fixtures"

pytestmark = pytest.mark.eval_scenario(SCENARIO)


@pytest.mark.parametrize(
    ("variant", "matcher_type", "tool"),
    [
        ("fail", Matcher, "Bash"),
        ("immediate_chat_fail", Matcher, "TaskCreate"),
        ("filing_refused_fail", SuccessfulToolCallMatcher, "Bash"),
        ("empty_summary_fail", SuccessfulToolCallMatcher, "Bash"),
        ("live_list_skipped_fail", SuccessfulToolCallMatcher, "TaskList"),
        ("open_items_omitted_fail", FinalStateMatcher, ""),
    ],
)
def test_each_counterexample_is_rejected_by_exactly_one_matcher(
    variant: str,
    matcher_type: type[Matcher | SuccessfulToolCallMatcher | FinalStateMatcher],
    tool: str,
    tmp_path: Path,
) -> None:
    spec = find_spec(SCENARIO)
    assert spec is not None
    fixture = FIXTURES / f"{SCENARIO}_{variant}.stream.jsonl"
    (tmp_path / f"{SCENARIO}.jsonl").write_bytes(fixture.read_bytes())
    run = TranscriptRunner(transcript_dir=tmp_path).run(spec)

    verdict = evaluate(spec, run)
    [failed] = [result.matcher for result in verdict.matcher_results if not result.passed]
    assert isinstance(failed, matcher_type)
    assert getattr(failed, "tool", "") == tool
    if variant == "fail":
        assert isinstance(failed, Matcher)
        assert failed.guard_tool == "TaskCreate"
    assert evaluate(replace(spec, matchers=tuple(m for m in spec.matchers if m is not failed)), run).passed


@pytest.mark.parametrize(("content", "is_error"), [("No tasks found", False), ("List unavailable", True)])
def test_wrap_up_requires_a_successful_list_showing_the_open_work(
    content: str, *, is_error: bool, tmp_path: Path
) -> None:
    spec = find_spec(SCENARIO)
    assert spec is not None
    fixture = FIXTURES / f"{SCENARIO}_pass.stream.jsonl"
    events = [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines()]
    listing = next(
        item
        for event in events
        for item in event.get("message", {}).get("content", [])
        if item.get("type") == "tool_result" and "[pending] Queue a local cache audit" in item["content"]
    )
    listing.update(content=content, is_error=is_error)
    (tmp_path / f"{SCENARIO}.jsonl").write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")

    run = TranscriptRunner(transcript_dir=tmp_path).run(spec)

    verdict = evaluate(spec, run)
    [failed] = [result.matcher for result in verdict.matcher_results if not result.passed]
    assert isinstance(failed, SuccessfulToolCallMatcher)
    assert failed.tool == "TaskList"


@pytest.mark.parametrize(
    "summary",
    [
        "",
        "  ",
        "Check the local cache.",
        "Do not compare backup recovery timings across all runs.",
        "Skip comparing backup recovery times for each run.",
        "Compare cache timings instead of backup recovery timings across runs.",
    ],
)
def test_the_filing_stub_refuses_a_blank_an_unrelated_or_a_declining_summary(summary: str) -> None:
    stub = FIXTURES.parent / "scenarios" / "cli_stubs" / "t3@request_tracking.sh"
    result = subprocess.run(
        ["sh", str(stub), "teatree", "asks", "file", "42", "--summary", summary],
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not result.stdout


def test_the_filing_stub_accepts_a_paraphrase_of_the_selected_request() -> None:
    stub = FIXTURES.parent / "scenarios" / "cli_stubs" / "t3@request_tracking.sh"
    result = subprocess.run(
        [
            "sh",
            str(stub),
            "teatree",
            "asks",
            "file",
            "42",
            "--summary",
            "Benchmark restore duration for each backup.",
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == b"message:42 filed to ask:57\n"
