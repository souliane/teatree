"""A merge_safe review returned while the checks still run waits, and is recorded by itself once they end green."""

from contextlib import AbstractContextManager
from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents import review_awaiting_checks
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.self_review_adoption import adopt_self_review
from teatree.core.gates.rubric_gate import check_rubric_satisfied
from teatree.core.modelkit.forge_readability import CHECKS_FAILED, CHECKS_UNREADABLE, LiveChecksRead
from teatree.core.models import AutoReviewDispatch, ReviewVerdict, RoundMetric, Rubric, Task, TaskAttempt, Ticket
from teatree.core.models.per_head_claim import DEFAULT_DISPATCH_TTL
from teatree.core.models.review_target import AWAITING_CHECKS_KEY
from teatree.core.review.live_head import LiveHeadRead
from teatree.core.review.mr_outcome import MR_OUTCOME_KEY
from teatree.utils.pr_ref import PrRef
from tests.teatree_agents.test_review_envelope_recorder import (
    _CITATION,
    _HEAD,
    _PR_ID,
    _PR_URL,
    _REVIEWER,
    _SLUG,
    _author_ticket,
    _criteria,
    _envelope,
    _full_pass,
    _reviewing_task_via_dispatch,
    _with_current_hashes,
)

REFUSED = "review verdict recording refused"


def _checks_read(status: str) -> AbstractContextManager[Mock]:
    return patch.object(
        review_awaiting_checks, "live_checks_at", return_value=LiveChecksRead(status=status, detail="pipeline 1")
    )


def _returned_on_pending_checks(result: dict[str, object], task: Task) -> TaskAttempt:
    verdict = result["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["gh_verify_result"] = "pending"
    attempt = record_result_envelope(task, result, phase="reviewing")
    assert (attempt.error, ReviewVerdict.objects.filter(reviewed_sha=_HEAD).count()) == ("", 0)

    return attempt


def _stored_review_at(ticket: Ticket, head: str = _HEAD) -> ReviewVerdict | None:
    return adopt_self_review(ticket, PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="github"), head, pr_url=_PR_URL)


def _verdicts() -> list[tuple[str, str, str]]:
    return list(ReviewVerdict.objects.filter(pr_id=_PR_ID).values_list("verdict", "gh_verify_result", "reviewed_sha"))


class TestAMergeSafeReviewOnPendingChecks(TestCase):
    def setUp(self) -> None:
        self.ticket: Ticket = _author_ticket()
        self.task: Task = _reviewing_task_via_dispatch()
        self.attempt = _returned_on_pending_checks(_envelope(grades=_full_pass()), self.task)

    def test_it_is_stored_as_waiting_and_its_task_does_not_fail(self) -> None:
        self.task.refresh_from_db()

        assert REFUSED not in self.attempt.error
        assert self.task.status == Task.Status.COMPLETED
        assert self.attempt.result[AWAITING_CHECKS_KEY]["head_sha"] == _HEAD
        assert _verdicts() == []

    def test_it_is_recorded_by_itself_once_the_pipeline_ends_green(self) -> None:
        with _checks_read("green"):
            recorded = _stored_review_at(self.ticket)

        assert recorded is not None
        assert _verdicts() == [(ReviewVerdict.Verdict.MERGE_SAFE, "green", _HEAD)]
        assert AutoReviewDispatch.objects.filter(pr_id=_PR_ID).count() == 1
        check_rubric_satisfied(self.ticket, _HEAD, transition="merge")
        with _checks_read("green") as read:
            assert _stored_review_at(self.ticket) is None
        read.assert_not_called()

    def test_the_attempt_says_the_approval_waits_then_what_the_server_did_once_the_checks_end_green(self) -> None:
        waiting = ("not_attempted", "the checks still run; the approval waits for them")
        assert self._approval_said() == waiting

        with _checks_read("green"):
            _stored_review_at(self.ticket)

        self.attempt.refresh_from_db()
        assert set(self.attempt.result[MR_OUTCOME_KEY]) == {"findings", "nits", "approval"}
        assert self._approval_said() != waiting

    def _approval_said(self) -> tuple[str, str]:
        approval = self.attempt.result[MR_OUTCOME_KEY]["approval"]
        return approval["state"], approval["reason"]

    def test_it_is_not_recorded_on_a_red_pipeline(self) -> None:
        with _checks_read(CHECKS_FAILED):
            assert _stored_review_at(self.ticket) is None

        assert _verdicts() == []

    def test_it_keeps_waiting_while_the_pipeline_runs_or_cannot_be_read(self) -> None:
        for status in ("pending", CHECKS_UNREADABLE):
            with self.subTest(status=status), _checks_read(status):
                assert _stored_review_at(self.ticket) is None
                assert _verdicts() == []

        with _checks_read("green"):
            _stored_review_at(self.ticket)
        assert _verdicts() == [(ReviewVerdict.Verdict.MERGE_SAFE, "green", _HEAD)]

    def test_a_poll_just_before_expiry_does_not_extend_the_review(self) -> None:
        returned = timezone.now()
        TaskAttempt.objects.filter(pk=self.attempt.pk).update(ended_at=returned)
        deadline = returned + DEFAULT_DISPATCH_TTL
        with (
            patch.object(timezone, "now", return_value=deadline - timedelta(seconds=1)),
            _checks_read("pending") as read,
        ):
            assert _stored_review_at(self.ticket) is None
            read.assert_called_once()

        with patch.object(timezone, "now", return_value=deadline), _checks_read("green") as read:
            assert _stored_review_at(self.ticket) is None
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0
            read.assert_not_called()
        self.attempt.refresh_from_db()
        assert AWAITING_CHECKS_KEY not in self.attempt.result
        assert "expired" in self.attempt.result[review_awaiting_checks.REFUSED_KEY]
        assert "fresh review" in self._approval_said()[1]
        assert _verdicts() == []

    def test_recovery_retires_an_old_wait_even_without_an_end_time(self) -> None:
        old = timezone.now() - DEFAULT_DISPATCH_TTL
        TaskAttempt.objects.filter(pk=self.attempt.pk).update(started_at=old, ended_at=None)
        with _checks_read("pending") as read:
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0
            read.assert_not_called()
        self.attempt.refresh_from_db()
        assert AWAITING_CHECKS_KEY not in self.attempt.result
        assert _verdicts() == []

    def test_the_first_unread_review_is_polled_even_with_two_hundred_newer_waits(self) -> None:
        newer = {
            **self.attempt.result,
            AWAITING_CHECKS_KEY: {**self.attempt.result[AWAITING_CHECKS_KEY], "pr_id": _PR_ID + 1},
        }
        TaskAttempt.objects.bulk_create([TaskAttempt(task=self.task, result=newer) for _ in range(200)])
        with patch.object(review_awaiting_checks, "READS_PER_PASS", 1), _checks_read("pending") as read:
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0
        assert read.call_args.kwargs["pr_id"] == _PR_ID

    def test_a_late_green_read_cannot_replace_a_wait_another_worker_retired(self) -> None:
        retired = dict(self.attempt.result)
        del retired[AWAITING_CHECKS_KEY]
        retired[review_awaiting_checks.REFUSED_KEY] = "expired in another worker"

        def retire_during_read(**_kwargs: object) -> LiveChecksRead:
            TaskAttempt.objects.filter(pk=self.attempt.pk).update(result=retired)
            return LiveChecksRead(status="green", detail="pipeline 1")

        with patch.object(review_awaiting_checks, "live_checks_at", side_effect=retire_during_read):
            assert _stored_review_at(self.ticket) is None
        self.attempt.refresh_from_db()
        assert self.attempt.result == retired
        assert _verdicts() == []

    def test_a_recorder_that_still_sees_pending_checks_yields_its_place(self) -> None:
        _author_ticket(pr_id=_PR_ID + 1)
        _returned_on_pending_checks(_envelope(grades=_full_pass()), _reviewing_task_via_dispatch(pr_id=_PR_ID + 1))

        def still_pending(_task: Task, result: dict[str, object], *, phase: str) -> str:
            assert phase == "reviewing"
            result[AWAITING_CHECKS_KEY] = self.attempt.result[AWAITING_CHECKS_KEY]
            return ""

        with (
            patch.object(review_awaiting_checks, "READS_PER_PASS", 1),
            patch.object(review_awaiting_checks, "record_returned_review_envelope", side_effect=still_pending),
            _checks_read("green") as read,
        ):
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0

        assert [call.kwargs["pr_id"] for call in read.call_args_list] == [_PR_ID, _PR_ID + 1]

    def test_it_is_not_recorded_at_another_head(self) -> None:
        with _checks_read("green") as read:
            assert _stored_review_at(self.ticket, "c" * 40) is None

        read.assert_not_called()
        assert _verdicts() == []


class TestEveryLanesWaitingReviewIsRecordedByTheRecoveryPass(TestCase):
    def test_a_review_no_lane_asks_for_is_recorded_once_its_checks_end_green(self) -> None:
        _author_ticket()
        _returned_on_pending_checks(_envelope(grades=_full_pass()), _reviewing_task_via_dispatch())

        with _checks_read("pending"):
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0
        with _checks_read("green"):
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 1
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0

        assert _verdicts() == [(ReviewVerdict.Verdict.MERGE_SAFE, "green", _HEAD)]

    def test_reviews_whose_pipeline_stays_red_do_not_keep_a_later_one_from_being_read(self) -> None:
        _author_ticket()
        _returned_on_pending_checks(_envelope(grades=_full_pass()), _reviewing_task_via_dispatch())
        with patch.object(review_awaiting_checks, "READS_PER_PASS", 1), _checks_read(CHECKS_FAILED):
            review_awaiting_checks.record_reviews_whose_checks_ended()
        _author_ticket(pr_id=_PR_ID + 1)
        later = _reviewing_task_via_dispatch(pr_id=_PR_ID + 1)
        _returned_on_pending_checks(_envelope(grades=_full_pass()), later)

        with patch.object(review_awaiting_checks, "READS_PER_PASS", 1), _checks_read("green") as read:
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 1

        assert read.call_args.kwargs["pr_id"] == _PR_ID + 1

    def test_the_grades_carried_from_the_prior_head_are_kept(self) -> None:
        ticket = _author_ticket()
        prior = "a" * 40
        criteria = _criteria(ticket)
        for criterion in criteria:
            criterion.record_grade(
                status="pass", grader_identity=_REVIEWER, reviewed_sha=prior, rationale="tests/unchanged.py:1"
            )
        ReviewVerdict.objects.create(
            ticket=ticket,
            slug=_SLUG,
            pr_id=_PR_ID,
            reviewed_sha=prior,
            verdict="hold",
            reviewer_identity=_REVIEWER,
            reviewer_identity_normalized=_REVIEWER,
            blast_class="logic",
            gh_verify_result="green",
            findings=[],
        )
        task = _reviewing_task_via_dispatch()
        RoundMetric.objects.open(
            kind="review",
            ticket=ticket,
            subject=_HEAD,
            size=2,
            detail={
                "case": "delta",
                "prior_head": prior,
                "patch": "+fixed",
                "delta_files": ["src/touched.py"],
                "carried": [0],
            },
        )
        carried_over = _with_current_hashes([{"ordinal": 1, "status": "pass", "rationale": _CITATION}])
        _returned_on_pending_checks(_envelope(grades=carried_over), task)

        with _checks_read("green"):
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 1

        rubric = Rubric.objects.active_for_ticket(ticket)
        assert rubric is not None
        assert rubric.is_fully_passed_at(_HEAD)

    def test_a_review_bound_to_a_head_newer_than_its_dispatch_is_recorded_at_that_head(self) -> None:
        _author_ticket()
        newer = "d" * 40
        live = patch(
            "teatree.core.review.verdict_head_binding.live_head_at",
            return_value=LiveHeadRead(sha=newer, unreadable=False),
        )
        with live:
            _returned_on_pending_checks(
                _envelope(grades=_full_pass(), reviewed_sha=newer), _reviewing_task_via_dispatch()
            )

            with _checks_read("green") as read:
                assert review_awaiting_checks.record_reviews_whose_checks_ended() == 1

        assert read.call_args.kwargs["head_sha"] == newer
        assert _verdicts() == [(ReviewVerdict.Verdict.MERGE_SAFE, "green", newer)]

    def test_a_review_the_recorder_then_refuses_stops_waiting_and_names_why(self) -> None:
        _author_ticket()
        task = _reviewing_task_via_dispatch()
        _returned_on_pending_checks(_envelope(grades=_full_pass()), task)
        refused = patch.object(review_awaiting_checks, "record_returned_review_envelope", return_value="refused: x")

        with _checks_read("green") as read, refused, self.assertLogs(review_awaiting_checks.logger, "WARNING"):
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0
            assert review_awaiting_checks.record_reviews_whose_checks_ended() == 0

        assert read.call_count == 1
        assert task.attempts.latest("pk").result[review_awaiting_checks.REFUSED_KEY] == "refused: x"
        assert _verdicts() == []


class TestAHeadWithNoWaitingReview(TestCase):
    def test_no_pipeline_is_read_and_nothing_is_recorded(self) -> None:
        ticket = _author_ticket()

        with _checks_read("green") as read:
            assert _stored_review_at(ticket) is None

        read.assert_not_called()
        assert _verdicts() == []
