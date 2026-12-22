"""A review the system already holds completes its dispatched task without a run, and the saving is recorded."""

from collections.abc import Sequence
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from teatree.agents.result_reuse import reusable_attempt
from teatree.agents.runner import _preflight
from teatree.core.models import (
    AutoReviewDispatch,
    Finding,
    MRReviewLock,
    PullRequest,
    ReviewHoldDisposition,
    ReviewVerdict,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity, pre_open_reviewer_identity, reviewer_lane

SLUG = "example-group/tooling/example-factory"
PR_ID = 7
URL = f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}"
HEAD = "b" * 40
BLOCKING = Finding(severity="major", kind="blocking", summary="the loop never ends", file="src/a.py", line=3)


def _record(
    identity: str,
    verdict: str = ReviewVerdict.Verdict.MERGE_SAFE,
    *,
    head: str = HEAD,
    findings: Sequence[Finding] = (),
) -> ReviewVerdict:
    return ReviewVerdict.record(
        pr_id=PR_ID,
        slug=SLUG,
        reviewed_sha=head,
        verdict=verdict,
        reviewer_identity=identity,
        findings=list(findings),
        conclude_review=False,
    )


def test_an_answered_hold_re_assignment_is_the_same_lane_as_the_review_it_follows() -> None:
    assert (
        reviewer_lane("cold-reviewer-9-answered-14")
        == reviewer_lane("Cold-Reviewer-9")
        != reviewer_lane(pre_open_reviewer_identity(9))
    )


class _Dispatched(TestCase):
    def setUp(self) -> None:
        self.author = Ticket.objects.create(
            overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED, issue_url=f"{URL}-work"
        )
        PullRequest.objects.create(ticket=self.author, url=URL, repo=SLUG, iid=str(PR_ID))
        self.claim = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=URL, overlay="t3-teatree")
        self.task = self.claim.task
        self.task.claim(claimed_by="worker")
        self.pre_open = TaskAttempt.objects.create(
            task=Task.objects.create(
                ticket=self.author, session=Session.objects.create(ticket=self.author), phase="reviewing"
            ),
            ended_at=timezone.now(),
            exit_code=0,
            result={
                "review_verdict": {"verdict": "merge_safe", "reviewed_sha": HEAD},
                "review_context": {"work_item": URL, "documents": ["https://example.test/spec"], "analysis": "read it"},
            },
            cost_usd=Decimal("1.25"),
            input_tokens=1000,
            output_tokens=500,
            cache_read_tokens=200,
            cache_write_tokens=50,
        )


class TestAPassAlreadyRecordedAtTheHeadIsNotReviewedAgain(_Dispatched):
    def test_the_dispatched_task_completes_without_a_run_and_records_what_it_saved(self) -> None:
        _record("cold-reviewer-7")

        attempt = reusable_attempt(self.task, phase="reviewing")

        assert attempt is not None
        assert attempt.result == {
            "reused_from": self.pre_open.pk,
            "phase": "reviewing",
            "saved_usd": 1.25,
            "saved_tokens": 1750,
        }
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.COMPLETED
        assert list(TaskAttempt.objects.filter(result__has_key="reused_from")) == [attempt]

    def test_the_dispatch_claim_and_the_review_lock_are_released_so_the_merge_is_not_held(self) -> None:
        _record("cold-reviewer-7")

        reusable_attempt(self.task, phase="reviewing")

        assert MRReviewLock.active_lock_for(slug=SLUG, pr_id=PR_ID) is None
        self.claim.refresh_from_db()
        assert self.claim.state == AutoReviewDispatch.State.RESOLVED

    def test_the_admission_seam_returns_the_reused_attempt_before_any_turn_is_opened(self) -> None:
        _record("cold-reviewer-7")

        attempt = _preflight(self.task, phase="reviewing", overlay_skill_metadata=None)

        assert isinstance(attempt, TaskAttempt)
        assert "reused_from" in attempt.result

    def test_a_pass_in_another_lane_is_not_the_review_this_run_would_record(self) -> None:
        _record(pre_open_reviewer_identity(PR_ID))

        assert reusable_attempt(self.task, phase="reviewing") is None

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.CLAIMED

    def test_a_hold_in_the_lane_is_not_a_pass(self) -> None:
        _record("cold-reviewer-7", ReviewVerdict.Verdict.HOLD)

        assert reusable_attempt(self.task, phase="reviewing") is None

    def test_a_pass_at_another_head_is_not_a_pass_at_this_one(self) -> None:
        _record("cold-reviewer-7", head="c" * 40)

        assert reusable_attempt(self.task, phase="reviewing") is None

    def test_a_pass_with_no_earlier_attempt_to_inherit_its_context_from_is_a_doubt_and_the_run_goes_ahead(self) -> None:
        _record("cold-reviewer-7")
        self.pre_open.delete()

        assert reusable_attempt(self.task, phase="reviewing") is None

    def test_no_verdict_means_the_run_goes_ahead(self) -> None:
        assert reusable_attempt(self.task, phase="reviewing") is None

    def test_a_phase_that_returns_no_verdict_is_never_reused(self) -> None:
        _record("cold-reviewer-7")

        assert reusable_attempt(self.task, phase="coding") is None


class TestAPassIsNotTheAnswerToAStandingHold(_Dispatched):
    def _assert_the_run_goes_ahead(self) -> None:
        assert reusable_attempt(self.task, phase="reviewing") is None

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.CLAIMED
        self.claim.refresh_from_db()
        assert self.claim.state != AutoReviewDispatch.State.RESOLVED

    def test_a_pass_that_predates_a_standing_hold_is_not_reused_by_the_review_answering_it(self) -> None:
        _record(assigned_reviewer_identity(PR_ID))
        _record(pre_open_reviewer_identity(PR_ID), ReviewVerdict.Verdict.HOLD, findings=[BLOCKING])

        self._assert_the_run_goes_ahead()

    def test_a_pass_recorded_after_a_standing_hold_without_answering_it_is_not_reused_either(self) -> None:
        _record(pre_open_reviewer_identity(PR_ID), ReviewVerdict.Verdict.HOLD, findings=[BLOCKING])
        _record(assigned_reviewer_identity(PR_ID))

        self._assert_the_run_goes_ahead()

    def test_a_pass_is_reused_again_once_the_hold_is_answered(self) -> None:
        hold = _record(pre_open_reviewer_identity(PR_ID), ReviewVerdict.Verdict.HOLD, findings=[BLOCKING])
        passed = _record(f"{assigned_reviewer_identity(PR_ID)}-answered-{hold.pk}")
        ReviewHoldDisposition.record(
            hold=hold,
            clearing_verdict=passed,
            points=[{"index": 0, "classification": "disproved_premise", "citation": "the loop ends at this head"}],
        )

        attempt = reusable_attempt(self.task, phase="reviewing")

        assert attempt is not None
        assert attempt.result["reused_from"] == self.pre_open.pk
