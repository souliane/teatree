"""A quality tool's run in a run pod passes only when the job's run, its result and the checkout all name the commit."""

import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agent_sandbox.placement import TIMED_OUT_STATUS, NoIdleSlotError, SeatWaitError
from teatree.agent_sandbox.quality_jobs import FAILED_STATUS, PASSED_STATUS, UNUSABLE_REQUEST_STATUS, QualityJobs
from teatree.agent_sandbox.slot_jobs import NEVER_RAN_STATUS, JobResult, JobRun, JobState
from teatree.utils.git_containment.checkout_content import QualityTool
from tests._git_repo import make_git_repo, run_git

TOOL = QualityTool.REVIEW_EVIDENCE


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, value in {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(name, value)
    return make_git_repo(tmp_path / "checkout")


def _head(repo: Path) -> str:
    return run_git(repo, "rev-parse", "HEAD")


def _job(answer: Callable[[str], JobRun] | BaseException, repo: Path) -> tuple[int, str]:
    head = _head(repo)
    effect = answer if isinstance(answer, BaseException) else (lambda *_args, **_kwargs: answer(head))
    with patch("teatree.agent_sandbox.slot_hooks.SlotJobs.run", side_effect=effect):
        return QualityJobs.run(TOOL, repo, head=head, base="main")


def test_a_pass_bound_to_the_commit_the_checkout_is_still_at_passes_with_the_tools_report(checkout: Path) -> None:
    status, report = _job(lambda head: JobRun(0, "2 changed tests", JobResult(JobState.PASSED, "", 0, head)), checkout)

    assert status == PASSED_STATUS
    assert report.splitlines() == [
        "2 changed tests",
        f"the {TOOL} checks passed in a run pod on commit {_head(checkout)}",
    ]


@pytest.mark.parametrize(
    "answer",
    [
        lambda _head: JobRun(1, "1 failed", JobResult(JobState.REFUSED, TOOL, 1)),
        lambda _head: JobRun(0, "", "the job left no result that could be read (FileNotFoundError)"),
        lambda _head: JobRun(0, "", JobResult(JobState.REFUSED, TOOL, 1)),
        lambda _head: JobRun(137, "", "the job left no result that could be read (FileNotFoundError)"),
        lambda _head: JobRun(NEVER_RAN_STATUS, "", "the job left no result that could be read (FileNotFoundError)"),
        lambda head: JobRun(NEVER_RAN_STATUS, "", JobResult(JobState.NEVER_RAN, "head", NEVER_RAN_STATUS)),
        lambda head: JobRun(TIMED_OUT_STATUS, "", JobResult(JobState.PASSED, "", 0, head)),
        SeatWaitError("every seat stayed held"),
        NoIdleSlotError("no run pod answered"),
    ],
    ids=[
        "refused",
        "no-result",
        "a-result-the-status-disagrees-with",
        "stopped-by-a-signal",
        "never-started",
        "judged-no-commit",
        "ran-out-of-time",
        "no-seat-in-time",
        "no-run-pod",
    ],
)
def test_anything_but_a_bound_pass_fails(checkout: Path, answer: Callable[[str], JobRun] | BaseException) -> None:
    status, report = _job(answer, checkout)

    assert status == FAILED_STATUS
    assert report


def test_a_pass_after_which_the_checkout_moved_is_no_verdict(checkout: Path) -> None:
    def moved(head: str) -> JobRun:
        run_git(checkout, "commit", "-q", "--allow-empty", "-m", "after the job")
        return JobRun(0, "", JobResult(JobState.PASSED, "", 0, head))

    status, report = _job(moved, checkout)

    assert status == FAILED_STATUS
    assert report.endswith(f"the checkout is now at {_head(checkout)}: no verdict")


def test_a_request_no_job_takes_starts_no_job(checkout: Path) -> None:
    with patch("teatree.agent_sandbox.slot_hooks.SlotJobs.run") as started:
        status, _report = QualityJobs.run(TOOL, checkout, head=_head(checkout), base="--upload-pack=x")

    assert status == UNUSABLE_REQUEST_STATUS
    started.assert_not_called()
