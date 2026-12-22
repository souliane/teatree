"""Bounded corrections: a wrong-head note names a full head, and a review the comment check refused is rewritten."""

import datetime as dt
import itertools
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import DIRTY_CHECKOUT_PREFIX
from teatree.core.modelkit.task_failure_taxonomy import (
    COMMENT_CHECK_PREFIX,
    HALT_STAMP,
    HELD_FOR_THE_OWNER,
    WRONG_HEAD_RETRY_PREFIX,
    FailureKind,
    RecoveryStrategy,
    classify_failure,
    recovery_strategy,
)
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.critic_dispatch import CRITIC_PHASE
from teatree.loop.transient_requeue import requeue_transient_failed, rewrite_owed
from teatree.loop.transient_requeue_correction import CORRECTIVE_MARKER, corrective_note, wrong_head_retry_head
from teatree.started_tickets import recovery
from tests._routed_dispatch_kit import admit_route_fallback_loop
from tests.factories import TaskFactory
from tests.teatree_started_tickets.test_started_tickets import (
    _HEAD,
    _forge_says,
    _outcome_of,
    _owner_questions,
    _reviewer,
)

_ticket_numbers = itertools.count(1)


def _comment_refused(what: str) -> str:
    return f"review verdict recording refused: {COMMENT_CHECK_PREFIX}a finding names the machinery behind it ({what!r})"


def test_wrong_head_correction_uses_only_a_full_sha() -> None:
    head = "a" * 40
    assert wrong_head_retry_head(f"{WRONG_HEAD_RETRY_PREFIX}{head}; checkout mismatch") == head
    assert wrong_head_retry_head(f"{WRONG_HEAD_RETRY_PREFIX}a123456; checkout mismatch") == ""
    assert wrong_head_retry_head("recording refused: checkout mismatch") == ""


class DirtyCheckoutRefusalTests(TestCase):
    def test_a_completion_refused_for_uncommitted_changes_earns_one_corrective_retry(self) -> None:
        error = f"{DIRTY_CHECKOUT_PREFIX} in 1 worktree(s), so the phase did not advance."
        assert classify_failure(error) == FailureKind.RECORDING_REFUSED
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.CORRECTIVE_RETRY
        for phase in ("coding", "testing", "reviewing"):
            with self.subTest(phase=phase):
                note = corrective_note(TaskFactory(phase=phase), error)

                assert note is not None
                assert "commit the changes that belong to this work" in note


class ARefusedReviewCommentIsRewrittenUpToThreeTimes(TestCase):
    def setUp(self) -> None:
        admit_route_fallback_loop()
        ticket = Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
        )
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

    def _refused(self, error: str) -> int:
        task = Task.objects.get(pk=self.task.pk)
        task.claim(claimed_by="loop-slot")
        TaskAttempt.objects.create(task=task, exit_code=1, error=error)
        task.fail(reason=error, by_holder=True)
        return requeue_transient_failed()

    def _reason(self) -> str:
        return Task.objects.get(pk=self.task.pk).execution_reason

    def test_each_refusal_earns_its_own_note_and_the_fourth_is_held(self) -> None:
        refusals = [_comment_refused(word) for word in ("claude", "teatree", "the factory")]

        reopened = [self._refused(refusal) for refusal in refusals]

        assert reopened == [1, 1, 1]
        assert self._reason().count(CORRECTIVE_MARKER) == 3
        assert all(refusal in self._reason() for refusal in refusals)
        assert self._refused(_comment_refused("anthropic")) == 0
        assert HALT_STAMP in self._reason()

    def test_the_same_refusal_twice_is_corrected_again_within_the_cap(self) -> None:
        refusal = _comment_refused("claude")

        assert [self._refused(refusal), self._refused(refusal)] == [1, 1]
        assert self._reason().count(CORRECTIVE_MARKER) == 2


class AColleagueReviewTheCommentCheckRefusedIsNotParkedWhileItsRewritesLast(TestCase):
    def setUp(self) -> None:
        admit_route_fallback_loop()
        self.ticket = _reviewer(380, reviewed_sha=_HEAD)
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="reviewing"
        )

    def _refused_then_swept(self, error: str) -> tuple[str, int]:
        task = Task.objects.get(pk=self.task.pk)
        task.claim(claimed_by="loop-slot")
        TaskAttempt.objects.create(task=task, exit_code=1, error=error)
        task.fail(reason=error, by_holder=True)
        with _forge_says("open"):
            swept = _outcome_of(self.ticket).action
        return swept, requeue_transient_failed()

    def test_the_sweep_waits_for_three_rewrites_and_the_fourth_refusal_takes_the_park_path(self) -> None:
        rewritten = [self._refused_then_swept(_comment_refused(word)) for word in ("claude", "teatree", "the factory")]

        assert rewritten == [("none: waiting", 1)] * 3
        swept, reopened = self._refused_then_swept(_comment_refused("anthropic"))
        assert (swept, reopened) == ("none: operational recovery cooling down", 0)
        self.ticket.refresh_from_db()
        cooled = {
            **recovery.states(self.ticket)["gate"],
            "after": (timezone.now() - dt.timedelta(minutes=1)).isoformat(),
        }
        self.ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"gate": cooled}})
        with _forge_says("open"):
            assert _outcome_of(self.ticket).action.startswith("parked")
        assert _owner_questions() == []


class ARewriteIsOwedOnlyToATaskTheRequeueStillTakes(TestCase):
    def test_a_refused_review_on_a_settled_ticket_owes_no_rewrite(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        task.claim(claimed_by="loop-slot")
        TaskAttempt.objects.create(task=task, exit_code=1, error=_comment_refused("claude"))
        task.fail(reason="refused", by_holder=True)
        task.refresh_from_db()
        assert rewrite_owed(task)

        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)
        task.refresh_from_db()

        assert not rewrite_owed(task)

    def _refused_review(self, *, attempt_error: str, reason: str = "refused") -> Task:
        ticket = Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        task.claim(claimed_by="loop-slot")
        TaskAttempt.objects.create(task=task, exit_code=1, error=attempt_error)
        task.fail(reason=reason, by_holder=True)
        task.refresh_from_db()
        return task

    def test_a_refused_review_whose_ticket_waits_owes_no_rewrite(self) -> None:
        task = self._refused_review(attempt_error=_comment_refused("claude"))
        assert rewrite_owed(task)
        task.ticket.record_wait("an admin is asked", until=timezone.now() + dt.timedelta(hours=1), set_by="test")
        task.refresh_from_db()

        assert not rewrite_owed(task)

    def test_a_refused_review_whose_phase_budget_halts_owes_no_rewrite(self) -> None:
        task = self._refused_review(attempt_error=_comment_refused("claude"))
        assert rewrite_owed(task)

        with patch("teatree.loop.transient_requeue._budget_halt_reason", return_value="the phase is out of budget"):
            assert not rewrite_owed(task)

    def test_the_failure_reason_stands_for_an_attempt_that_recorded_no_error(self) -> None:
        task = self._refused_review(attempt_error="", reason=_comment_refused("claude"))

        assert rewrite_owed(task)


@pytest.mark.parametrize("phase", ["reviewing", CRITIC_PHASE])
def test_a_wording_refusal_held_for_the_owner_earns_no_rewrite(phase: str) -> None:
    held = f"{_comment_refused('claude')}; {HELD_FOR_THE_OWNER}"

    assert corrective_note(TaskFactory.build(phase=phase), held) is None


def test_a_critic_comment_check_refusal_still_earns_one_correction_only() -> None:
    refusal = _comment_refused("claude")
    corrected = TaskFactory.build(phase=CRITIC_PHASE, execution_reason=f"brief\n{CORRECTIVE_MARKER} rewrite the NIT")

    assert corrective_note(TaskFactory.build(phase=CRITIC_PHASE), refusal) is not None
    assert corrective_note(corrected, refusal) is None
