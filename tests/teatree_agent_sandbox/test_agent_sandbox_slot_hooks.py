"""A slot's hooks pass only when the job's exit status and its result both say so; any disagreement is an abort."""

from unittest.mock import patch

import pytest

from teatree.agent_sandbox.placement import CaptureLimits
from teatree.agent_sandbox.slot_hooks import HooksNeverRanError, SlotHooks, aborted, refused, waited_for_a_seat
from teatree.agent_sandbox.slot_jobs import GateHooks, JobResult, JobRun, JobState, SlotJobs
from teatree.core.forge_push_verdict import PushFailure

HOOKS = SlotHooks(
    "the repository's commit hooks", "the commit", "the gates of the commit", "git hook run", CaptureLimits(1.0, 10.0)
)
PASSED_RESULT = JobResult(JobState.PASSED, "", 0)


def _verdict_of(run: JobRun) -> PushFailure:
    with patch.object(SlotJobs, "run", return_value=run):
        return HOOKS.verdict("/nonexistent", GateHooks("commit")).failure


@pytest.mark.parametrize(
    ("run", "failure"),
    [
        (JobRun(0, "", PASSED_RESULT), PushFailure.NONE),
        (JobRun(1, "said no", JobResult(JobState.REFUSED, "pre-commit", 1)), PushFailure.GATE_REFUSED),
        (JobRun(1, "said no", PASSED_RESULT), PushFailure.GATE_ABORTED),
        (JobRun(0, "", "the job left no result that could be read"), PushFailure.GATE_ABORTED),
        (JobRun(0, "", JobResult(JobState.REFUSED, "pre-commit", 1)), PushFailure.GATE_ABORTED),
        (JobRun(137, "Killed", PASSED_RESULT), PushFailure.GATE_ABORTED),
        (JobRun(2, "Failed to init hooks", JobResult(JobState.REFUSED, "prek", 2)), PushFailure.GATE_ABORTED),
    ],
    ids=[
        "both-pass",
        "both-refuse",
        "a-result-cannot-pass-a-failed-run",
        "a-run-with-no-result-is-no-pass",
        "a-result-that-disagrees-is-no-pass",
        "a-signal-overrides-the-result",
        "prek-could-not-fetch-its-hooks",
    ],
)
def test_a_verdict_needs_the_exit_status_and_the_result_to_agree(run: JobRun, failure: PushFailure) -> None:
    assert _verdict_of(run) is failure


def test_a_job_whose_steps_never_started_is_no_verdict_at_all() -> None:
    with pytest.raises(HooksNeverRanError, match="status 126"):
        _verdict_of(JobRun(126, "", "the job left no result that could be read"))


def test_a_commits_refusal_and_abort_name_the_commit_and_never_read_as_a_push_seat_wait() -> None:
    refusal = refused("the repository's commit hooks", "no", subject="the commit")
    abort = aborted("every seat stayed held", gates="the gates of the commit")

    assert refusal.detail.startswith("the repository's commit hooks refused the commit:")
    assert abort.detail.startswith("the gates of the commit did not reach a verdict (")
    assert not waited_for_a_seat(abort.detail)
