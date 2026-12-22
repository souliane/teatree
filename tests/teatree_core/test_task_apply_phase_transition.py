"""Regression tests for ``Task._apply_phase_transition``.

The orphan sweep can mark a second reviewing task COMPLETED on a
reviewer-role ticket that already advanced to REVIEW_DELIVERED, and a re-review of
a new head SHA does the same deliberately. Either way the tick must survive and
the ticket must stay REVIEW_DELIVERED — ``mark_reviewed_externally`` self-loops there
rather than raising ``TransitionNotAllowed``, the same shape an earlier change gave its
sibling ``mark_review_no_action``.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.review_state import ReviewState
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX
from teatree.core.models import DeferredQuestion, PullRequest, ReviewVerdict, Session, Task, TaskAttempt, Ticket
from teatree.core.models.errors import NoPlanArtifactError
from teatree.core.models.task_phase_disposition import phase_output_reached
from teatree.core.models.trivial_plan_skip import mark_trivial_plan_skip
from teatree.utils.git import head_sha
from tests.factories import planned_ticket, record_test_plan
from tests.teatree_core._self_review_helpers import (
    FAILURE_SCENARIO,
    HELD_FINDINGS,
    HELD_SHA,
    author_ticket,
    completed_self_review,
    self_review_result,
)
from tests.teatree_core.conftest import (
    linked_test_checkout,
    record_maker_review_for_test,
    record_review_context_for_test,
    record_testing_pass_for_test,
)


class TestApplyPhaseTransitionGuardsTerminalReviewer(TestCase):
    """Completing a reviewing task on a REVIEW_DELIVERED reviewer ticket never crashes the tick.

    The invariant is "the tick survives and the ticket stays
    REVIEW_DELIVERED", not "the FSM refuses". The refusal was only ever the
    mechanism, and it was the *crash source*: a second reviewing task on a
    terminal ticket raised ``TransitionNotAllowed`` and the guard in
    ``_apply_phase_transition`` had to skip it. ``mark_reviewed_externally``
    now self-loops on REVIEW_DELIVERED — the same fix an earlier change applied to its sibling
    ``mark_review_no_action`` in the same file — so the completion is an
    idempotent no-op at the FSM level and the re-review of a new head SHA can
    re-stamp the reviewed-at record.
    """

    def test_completed_reviewing_task_on_terminal_ticket_stays_review_posted(self) -> None:
        # Reviewer-role ticket already advanced through review and is now
        # REVIEW_DELIVERED (terminal). The orphan sweep then completes a
        # second reviewing task on the same ticket.
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.REVIEW_DELIVERED,
        )
        session = Session.objects.create(ticket=ticket, agent_id="t")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            status=Task.Status.COMPLETED,
        )
        record_review_context_for_test(ticket)

        # Before, this raised TransitionNotAllowed and crashed the tick.
        task._apply_phase_transition()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED, (
            f"ticket state must remain REVIEW_DELIVERED, got {ticket.state}"
        )

    def test_reviewer_ticket_in_source_state_still_advances(self) -> None:
        # Guard must not regress the happy path: a reviewer-role ticket
        # still in a source state of mark_reviewed_externally() (here
        # NOT_STARTED, the lowest state on the source list) must advance
        # to REVIEW_DELIVERED when its reviewing task completes.
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
        )
        session = Session.objects.create(ticket=ticket, agent_id="t")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            status=Task.Status.COMPLETED,
        )
        record_review_context_for_test(ticket)

        fired = task._apply_phase_transition()

        ticket.refresh_from_db()
        assert fired is True, "reviewer ticket in a source state must advance"
        assert ticket.state == Ticket.State.REVIEW_DELIVERED

    def test_mark_reviewed_externally_is_idempotent_when_called_directly_on_terminal(self) -> None:
        # The crash is gone at the source: the transition self-loops on
        # REVIEW_DELIVERED instead of raising, so neither the orphan sweep nor a
        # re-review of a new head SHA can wedge the tick.
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.REVIEW_DELIVERED,
        )
        session = Session.objects.create(ticket=ticket, agent_id="t")
        Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            status=Task.Status.COMPLETED,
        )
        record_review_context_for_test(ticket)

        ticket.mark_reviewed_externally()

        assert ticket.state == Ticket.State.REVIEW_DELIVERED


class TestSkippedReviewerTaskOrdering(TestCase):
    def _skipped_task(self, ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="review-skip")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
        TaskAttempt.objects.create(task=task, result={"review_skipped": True})
        return task

    def test_skip_before_real_review_records_no_action(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
            issue_url="https://github.com/owner/repo/pull/21",
            extra={"reviewed_sha": "a" * 40},
        )
        assert self._skipped_task(ticket)._apply_phase_transition()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert ticket.extra["last_review_state"] == ReviewState.REVIEWED_NO_ACTION.value

    def test_skip_after_real_review_preserves_approval(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.REVIEW_DELIVERED,
            issue_url="https://github.com/owner/repo/pull/22",
            extra={"reviewed_sha": "a" * 40, "last_review_state": ReviewState.APPROVED.value},
        )
        assert not self._skipped_task(ticket)._apply_phase_transition()
        ticket.refresh_from_db()
        assert ticket.extra["last_review_state"] == ReviewState.APPROVED.value

    def test_claimed_sibling_prevents_no_action(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.REVIEWER, state=Ticket.State.NOT_STARTED)
        skipped = self._skipped_task(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="real-review")
        Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.CLAIMED)

        assert not skipped._apply_phase_transition()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED
        assert "last_review_state" not in ticket.extra


class TestApplyPhaseTransitionChainsParentTask(TestCase):
    """The completing task is threaded as ``parent_task`` of the next phase.

    A phase-boundary brief is warm only if the next-phase task chains back to
    the task that just finished — ``agents.prompt._parent_result_summary``
    reads ``task.parent_task``'s last attempt. Before this the FSM transition
    scheduled the next phase with ``parent_task=None`` (a cold brief).
    """

    def _author_ticket(self, state: str) -> Ticket:
        return planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=state)

    def _completed_task(self, ticket: Ticket, phase: str) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.COMPLETED)

    def test_coding_completion_chains_testing_task_to_the_coder(self) -> None:
        ticket = self._author_ticket(Ticket.State.PLAN_RECORDED)
        coding_task = self._completed_task(ticket, "coding")

        assert coding_task._apply_phase_transition() is True

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        testing = Task.objects.get(ticket=ticket, phase="testing")
        assert testing.parent_task_id == coding_task.pk

    def test_testing_completion_chains_review_task_to_the_tester(self) -> None:
        ticket = self._author_ticket(Ticket.State.CODED)
        testing_task = self._completed_task(ticket, "testing")
        record_testing_pass_for_test(testing_task)

        assert testing_task._apply_phase_transition() is True

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        review = Task.objects.get(ticket=ticket, phase="reviewing")
        assert review.parent_task_id == testing_task.pk


class TestApplyPhaseTransitionCodingBeforePlanned(TestCase):
    """A coding completion that lands before PLAN_RECORDED advances only on a recorded plan decision.

    ``code_direct`` is the edge for a ticket whose plan was recorded off the WORK_STARTED
    rung (``ticket plan`` / ``skip-planning`` on an early ticket), so its coding task
    was legitimately minted. Without a plan decision the completion escalates as a
    wedge and never raises mid-completion.

    """

    def _completed_coding_task(self, ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)

    def test_a_skip_planned_early_ticket_advances_to_coded_and_chains_testing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        mark_trivial_plan_skip(ticket, reason="one-line constant bump")
        coding_task = self._completed_coding_task(ticket)

        fired = coding_task._apply_phase_transition()

        ticket.refresh_from_db()
        assert fired is True
        assert ticket.state == Ticket.State.CODED
        assert Task.objects.get(ticket=ticket, phase="testing").parent_task_id == coding_task.pk

    def test_a_planned_early_ticket_advances_to_coded(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        record_test_plan(ticket)

        assert self._completed_coding_task(ticket)._apply_phase_transition() is True

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED

    def test_an_unplanned_early_ticket_does_not_advance_and_does_not_raise(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        coding_task = self._completed_coding_task(ticket)

        fired = coding_task._apply_phase_transition()

        ticket.refresh_from_db()
        assert fired is False
        assert ticket.state == Ticket.State.NOT_STARTED
        assert not Task.objects.filter(ticket=ticket, phase="testing").exists()


class TestPlanningCompletionOnAnEarlyPlannedTicket(TestCase):
    """A planning completion with a recorded plan has one resolution: walk scope -> start -> plan."""

    def _completed_planning(self, state: str) -> tuple[Ticket, Task]:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=state)
        record_test_plan(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        task = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)
        return ticket, task

    def test_live_and_replayed_completions_advance_to_plan_recorded_and_mint_coding(self) -> None:
        for state in (Ticket.State.NOT_STARTED, Ticket.State.SCOPED):
            with self.subTest(state=state, path="live"):
                ticket, task = self._completed_planning(state)

                assert task._apply_phase_transition() is True

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.PLAN_RECORDED
                assert Task.objects.filter(ticket=ticket, phase="coding", parent_task=task).count() == 1
            with self.subTest(state=state, path="replay"):
                ticket, _task = self._completed_planning(state)

                Task.objects.filter(ticket=ticket).replay_orphaned_transitions()

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.PLAN_RECORDED
        assert not DeferredQuestion.objects.exists()

    def test_claimed_complete_advances_a_not_started_planned_ticket(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR)
        record_test_plan(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        task = Task.objects.create(ticket=ticket, session=session, phase="planning")
        task.claim(claimed_by="loop")

        task.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).count() == 1

    def test_work_started_without_a_plan_still_refuses(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        task = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)

        with pytest.raises(NoPlanArtifactError):
            task._apply_phase_transition()


class TestPlanningReplayWithActiveWork(TestCase):
    def test_replay_queues_planned_work_only_when_no_other_task_is_active(self) -> None:
        for sibling_status in (None, Task.Status.PENDING, Task.Status.CLAIMED):
            with self.subTest(sibling_status=sibling_status):
                ticket = Ticket.objects.create(
                    overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED
                )
                record_test_plan(ticket)
                session = Session.objects.create(ticket=ticket, agent_id="planning")
                sibling = (
                    Task.objects.create(ticket=ticket, session=session, phase="testing")
                    if sibling_status is not None
                    else None
                )
                if sibling_status == Task.Status.CLAIMED and sibling is not None:
                    sibling.claim(claimed_by="worker")
                planning = Task.objects.create(
                    ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED
                )

                Task.objects.filter(ticket=ticket).replay_orphaned_transitions()

                remaining = list(ticket.tasks.exclude(pk=planning.pk))
                if sibling is None:
                    assert len(remaining) == 1
                    assert remaining[0].parent_task_id == planning.pk
                else:
                    assert [task.pk for task in remaining] == [sibling.pk]


class TestApplyPhaseTransitionEscalation(TestCase):
    """Invariant: an FSM lifecycle transition must never fail silently.

    When no guard matches AND the ticket is behind the phase's target (a genuine
    wedge, not an idempotent replay), a durable ``DeferredQuestion`` is recorded
    so the operator is told, instead of the old silent ``return False``.
    """

    def _completed_task(self, ticket: Ticket, phase: str) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.COMPLETED)

    def test_wedged_coding_completion_records_a_deferred_question(self) -> None:
        from teatree.core.models.deferred_question import DeferredQuestion

        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        coding_task = self._completed_task(ticket, "coding")

        fired = coding_task._apply_phase_transition()

        assert fired is False
        pending = DeferredQuestion.pending()
        assert pending.count() == 1, "a genuine FSM wedge must escalate, never silently drop"
        assert "FSM wedge" in pending.first().question
        assert pending.first().audience == DeferredQuestion.Audience.INTERNAL

    def test_wedge_escalation_is_deduped_across_replays(self) -> None:
        from teatree.core.models.deferred_question import DeferredQuestion

        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        coding_task = self._completed_task(ticket, "coding")

        coding_task._apply_phase_transition()
        coding_task._apply_phase_transition()

        assert DeferredQuestion.pending().count() == 1, "an at-least-once replay must not flood the question queue"

    def test_a_dismissed_wedge_is_never_re_raised_by_a_replay(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        coding_task = self._completed_task(ticket, "coding")
        coding_task._apply_phase_transition()
        DeferredQuestion.pending().get().mark_stale("operator dismissed")

        Task.objects.filter(ticket=ticket).replay_orphaned_transitions()
        Task.objects.filter(ticket=ticket).replay_orphaned_transitions()

        assert DeferredQuestion.objects.count() == 1
        assert not DeferredQuestion.pending().exists()

    def test_a_new_completed_task_on_the_same_wedge_records_its_own_row(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        self._completed_task(ticket, "coding")._apply_phase_transition()
        DeferredQuestion.pending().get().mark_stale("operator dismissed")

        self._completed_task(ticket, "coding")._apply_phase_transition()

        assert DeferredQuestion.objects.count() == 2
        assert DeferredQuestion.pending().count() == 1

    def test_a_re_plan_completed_past_plan_recorded_queues_its_coding_task_once(self) -> None:
        for state in (Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED):
            with self.subTest(state=state):
                ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=state)
                record_test_plan(ticket)
                planning = self._completed_task(ticket, "planning")

                planning._apply_phase_transition()
                Task.objects.filter(ticket=ticket).replay_orphaned_transitions()

                coding = Task.objects.get(ticket=ticket, phase="coding")
                assert coding.parent_task_id == planning.pk
                assert coding.status == Task.Status.PENDING
        assert not DeferredQuestion.objects.exists()

    def test_a_re_plan_whose_coding_mint_is_refused_records_the_refusal(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED)
        planning = self._completed_task(ticket, "planning")

        planning._apply_phase_transition()
        planning._apply_phase_transition()

        assert not Task.objects.filter(ticket=ticket, phase="coding").exists()
        row = DeferredQuestion.pending().get()
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert "no PlanArtifact" in row.question

    def test_an_old_planning_task_on_merged_work_queues_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.RETRO_RECORDED)
        record_test_plan(ticket)

        self._completed_task(ticket, "planning")._apply_phase_transition()

        assert not Task.objects.filter(ticket=ticket, phase="coding").exists()
        assert not DeferredQuestion.objects.exists()

    def test_a_planning_completion_already_followed_by_a_task_queues_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        record_test_plan(ticket)
        planning = self._completed_task(ticket, "planning")
        self._completed_task(ticket, "coding").delete()
        Task.objects.create(ticket=ticket, session=planning.session, phase="coding", status=Task.Status.FAILED)

        planning._apply_phase_transition()

        assert Task.objects.filter(ticket=ticket, phase="coding").count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_an_unplanned_early_planning_completion_stays_put_with_one_internal_row(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        planning = self._completed_task(ticket, "planning")

        assert planning._apply_phase_transition() is False

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED
        assert DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.INTERNAL).count() == 1
        assert not DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION).exists()

    def test_idempotent_replay_past_target_does_not_escalate(self) -> None:
        from teatree.core.models.deferred_question import DeferredQuestion

        # A coding task completing on a ticket already advanced to TESTED (past
        # coding's CODED target) is an idempotent replay, not a wedge.
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        coding_task = self._completed_task(ticket, "coding")

        fired = coding_task._apply_phase_transition()

        assert fired is False
        assert DeferredQuestion.pending().count() == 0, "an idempotent replay must not escalate"

    def test_free_form_phase_does_not_escalate(self) -> None:
        from teatree.core.models.deferred_question import DeferredQuestion

        # A non-lifecycle phase (no FSM target) legitimately no-ops.
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED)
        task = self._completed_task(ticket, "architectural_review")

        fired = task._apply_phase_transition()

        assert fired is False
        assert DeferredQuestion.pending().count() == 0


class TestApplyPhaseTransitionReReadsStateUnderLock(TestCase):
    """The state read + guard + advance happen inside ONE atomic, re-reading under a lock.

    Reading the ticket state OUTSIDE the write transaction (the previous
    ``refresh_from_db`` before ``transaction.atomic()``) let two concurrent
    completions both read the same stale state and both fire the transition —
    two ``schedule_*`` tasks + two Sessions (double-fire). The fix re-reads the
    ticket under ``select_for_update`` INSIDE the atomic, so on the production
    BEGIN IMMEDIATE backend the second completion sees the first's committed
    state and no-ops.
    """

    def _completed_coding_task(self, ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)

    def test_ticket_is_re_read_under_select_for_update_inside_atomic(self) -> None:
        from django.db import connection
        from django.db.models.query import QuerySet

        ticket = planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        coding_task = self._completed_coding_task(ticket)

        real_sfu = QuerySet.select_for_update
        locked_reads: list[bool] = []

        def sfu_spy(qs: QuerySet, *args: object, **kwargs: object) -> QuerySet:
            if qs.model is Ticket:
                locked_reads.append(connection.in_atomic_block)
            return real_sfu(qs, *args, **kwargs)

        with patch.object(QuerySet, "select_for_update", sfu_spy):
            fired = coding_task._apply_phase_transition()

        assert fired is True
        # The ticket IS re-read under a row lock (the previous shape read state
        # via a bare refresh_from_db OUTSIDE the atomic — zero Ticket
        # select_for_update in this path), and every such read is inside the
        # atomic block.
        assert locked_reads, "the ticket must be re-read under select_for_update inside the transition"
        assert all(locked_reads), "every ticket lock-read must happen inside the atomic block"


class TestApplyPhaseTransitionUnshippableReviewDisposition(TestCase):
    """A no-diff review holds the ticket until the settlement sweep proves a disposition."""

    def _completed_reviewing_task(self, ticket: Ticket) -> Task:
        record_review_context_for_test(ticket)
        record_maker_review_for_test(ticket, "a" * 40)
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        return Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)

    def test_no_shippable_diff_holds_without_worktree(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        review_task = self._completed_reviewing_task(ticket)

        with patch.object(Ticket, "has_shippable_diff", return_value=False):
            fired = review_task._apply_phase_transition()

        ticket.refresh_from_db()
        assert fired is True
        assert ticket.state == Ticket.State.SELF_REVIEWED
        hold = ticket.extra.get("shipping_hold")
        assert hold["reason"] == "no worktree row"
        assert "no shippable diff" in hold["skipped"]
        assert hold["held_at"]
        assert "shipping_skipped" not in ticket.extra
        assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()

    def test_shippable_diff_stays_reviewed_and_schedules_shipping(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        review_task = self._completed_reviewing_task(ticket)

        with patch.object(Ticket, "has_shippable_diff", return_value=True):
            fired = review_task._apply_phase_transition()

        ticket.refresh_from_db()
        assert fired is True
        assert ticket.state == Ticket.State.SELF_REVIEWED, "a shippable review must NOT be auto-ignored"
        assert Task.objects.filter(ticket=ticket, phase="shipping").exists()


class TestTransitionSourceStatesDerivation(TestCase):
    """The mark_reviewed_externally source set is DERIVED from the FSM, not hand-listed."""

    def test_derives_declared_source_states(self) -> None:
        from teatree.core.models.task_phase_disposition import transition_source_states

        assert transition_source_states("mark_reviewed_externally") == {
            Ticket.State.NOT_STARTED,
            Ticket.State.SCOPED,
            Ticket.State.WORK_STARTED,
            Ticket.State.PLAN_RECORDED,
            Ticket.State.CODED,
            Ticket.State.TESTED,
            Ticket.State.SELF_REVIEWED,
            # The re-review self-loop: a new head SHA schedules a second review
            # on an already-REVIEW_DELIVERED reviewer ticket, whose completion must
            # be able to re-stamp the reviewed-at record.
            Ticket.State.REVIEW_DELIVERED,
        }

    def test_wildcard_transition_yields_empty_set(self) -> None:
        from teatree.core.models.task_phase_disposition import transition_source_states

        # teardown is not a Ticket transition; an unknown name yields nothing.
        assert transition_source_states("no_such_transition") == set()


class TestTerminalTicketsCannotBeAdvanced(TestCase):
    """No lifecycle phase advances a ticket that already reached a terminal state.

    This is the premise ``replay_orphaned_transitions`` rests on when it drops
    terminal tickets from its candidate set: if no phase can move one, a crash
    can have dropped nothing, so skipping them loses no recovery. It is also what
    ``escalate_unmatched_phase_transition`` already assumes ("a terminal ticket is
    never a wedge"). A future branch that advanced out of a terminal state would
    make the sweep's exclusion silently lossy, so the premise is pinned here
    rather than argued in prose.
    """

    PHASES = ("scoping", "planning", "coding", "testing", "reviewing", "shipping")

    def test_no_phase_moves_a_terminal_ticket(self) -> None:
        for state in sorted(Ticket.marker_release_states()):
            for role in (Ticket.Role.AUTHOR, Ticket.Role.REVIEWER):
                for phase in self.PHASES:
                    with self.subTest(state=str(state), role=str(role), phase=phase):
                        ticket = Ticket.objects.create(overlay="test", role=role, state=state)
                        session = Session.objects.create(ticket=ticket, agent_id="a")
                        task = Task.objects.create(
                            ticket=ticket,
                            session=session,
                            phase=phase,
                            status=Task.Status.COMPLETED,
                        )
                        if role == Ticket.Role.REVIEWER and phase == "reviewing":
                            record_review_context_for_test(ticket)

                        task._apply_phase_transition()

                        ticket.refresh_from_db()
                        assert ticket.state == state, (
                            f"{phase} advanced a terminal {state} ticket to {ticket.state} — "
                            "the replay sweep's terminal exclusion would now drop a real recovery"
                        )


class TestPhaseOutputReached(TestCase):
    """The at-or-past comparison the wedge check and the landing evidence share.

    ``Ticket.has_completed_phase`` stops at PR_OPENED by design, so it cannot answer for a
    shipped ticket already in peer review. This runs the FULL author ladder, which is what
    lets ``core.models.phase_landing`` tell a landed phase from an unfinished one.
    """

    def _ticket(self, state: str) -> Ticket:
        return Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, state=state)

    def test_states_past_shipped_have_reached_the_shipping_output(self) -> None:
        for state in (
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
            Ticket.State.MERGED,
            Ticket.State.RETRO_RECORDED,
            Ticket.State.DELIVERED,
        ):
            assert phase_output_reached(self._ticket(state), "shipping") is True, state

    def test_a_state_behind_the_target_has_not(self) -> None:
        assert phase_output_reached(self._ticket(Ticket.State.SELF_REVIEWED), "shipping") is False

    def test_the_short_verb_spelling_normalizes(self) -> None:
        assert phase_output_reached(self._ticket(Ticket.State.REVIEW_REQUESTED), "ship") is True

    def test_an_off_ladder_state_and_a_free_form_phase_both_answer_false(self) -> None:
        assert phase_output_reached(self._ticket(Ticket.State.REVIEW_DELIVERED), "shipping") is False
        assert phase_output_reached(self._ticket(Ticket.State.IGNORED), "shipping") is False
        assert phase_output_reached(self._ticket(Ticket.State.DELIVERED), "bughunt") is False


def _returned_self_review(ticket: Ticket, verdict: str) -> TaskAttempt:
    session = Session.objects.create(ticket=ticket, agent_id="review")
    task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
    task.claim(claimed_by="self-reviewer")
    if verdict == "merge_safe":
        with TemporaryDirectory() as root:
            checkout = linked_test_checkout(ticket, Path(root))
            result = self_review_result(verdict, reviewed_sha=head_sha(str(checkout)))
            return record_result_envelope(task, result, phase="reviewing")
    with patch.object(Ticket, "has_shippable_diff", return_value=True):
        return record_result_envelope(task, self_review_result(verdict), phase="reviewing")


def _coding_tasks(ticket: Ticket) -> list[Task]:
    return list(Task.objects.filter(ticket=ticket, phase="coding"))


def _replay() -> None:
    with patch.object(Ticket, "has_shippable_diff", return_value=True):
        Task.objects.replay_orphaned_transitions()


class TestASelfReviewHoldKeepsTheTicketTested(TestCase):
    """An author's self-review HOLD on a TESTED ticket queues its findings as rework, never shipping."""

    def test_the_live_path_keeps_a_hold_in_tested_with_one_rework_carrying_every_finding(self) -> None:
        ticket = author_ticket()

        attempt = _returned_self_review(ticket, "hold")

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        [rework] = _coding_tasks(ticket)
        assert rework.status == Task.Status.PENDING
        assert rework.parent_task_id == attempt.task_id
        for finding in HELD_FINDINGS:
            assert str(finding["summary"]) in rework.execution_reason
            assert f"{finding['file']}:{finding['line']}" in rework.execution_reason
        assert HELD_SHA in rework.execution_reason
        assert FAILURE_SCENARIO in rework.execution_reason
        assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()

    def test_the_live_path_advances_a_merge_safe_to_self_reviewed_with_shipping(self) -> None:
        ticket = author_ticket()

        attempt = _returned_self_review(ticket, "merge_safe")

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert Task.objects.filter(ticket=ticket, phase="shipping", status=Task.Status.PENDING).exists()
        assert not _coding_tasks(ticket)

    def test_replaying_a_held_review_mints_one_rework_and_never_re_mints_it_after_it_fails(self) -> None:
        ticket = author_ticket()
        held = completed_self_review(ticket, "hold")

        _replay()
        _replay()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        [rework] = _coding_tasks(ticket)
        assert rework.parent_task_id == held.pk
        rework.fail(reason="the coder crashed", by_holder=False)

        _replay()

        assert _coding_tasks(ticket) == [rework]
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED

    def test_completing_the_rework_re_enters_testing(self) -> None:
        ticket = author_ticket()
        _returned_self_review(ticket, "hold")
        [rework] = _coding_tasks(ticket)
        rework.claim(claimed_by="coder")

        rework.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        [testing] = Task.objects.filter(ticket=ticket, phase="testing", status=Task.Status.PENDING)
        assert testing.parent_task_id == rework.pk

    def test_a_coding_completion_after_a_merge_safe_self_review_stays_tested(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "merge_safe")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        coding = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)

        assert coding._apply_phase_transition() is False

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert not Task.objects.filter(ticket=ticket, phase="testing").exists()

    def test_a_verdict_spelled_in_capitals_still_holds(self) -> None:
        ticket = author_ticket()

        _returned_self_review(ticket, " HOLD ")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert len(_coding_tasks(ticket)) == 1

    def test_an_open_pull_request_does_not_exempt_a_pre_ship_hold(self) -> None:
        ticket = author_ticket()
        PullRequest.objects.create(
            ticket=ticket,
            overlay="test",
            url="https://gitlab.com/souliane/teatree/-/merge_requests/7",
            repo="souliane/teatree",
        )

        forge = MagicMock(spec=CodeHostBackend)
        forge.fetch_pr_changed_paths.return_value = ["src/teatree/x.py", "src/teatree/y.py"]
        with (
            patch(
                "teatree.core.review.verdict_head_binding.live_head_at",
                return_value=LiveHeadRead(sha=HELD_SHA, unreadable=False),
            ),
            patch.object(CodeHostQuery, "for_ref", side_effect=lambda ref, **_kwargs: CodeHostQuery(ref, forge)),
        ):
            attempt = _returned_self_review(ticket, "hold")

        assert attempt.error == ""
        assert ReviewVerdict.objects.get(slug="souliane/teatree", pr_id=7).verdict == "hold"
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert len(_coding_tasks(ticket)) == 1

    def test_an_unrelated_coding_completion_queues_the_rework_instead_of_discharging_the_hold(self) -> None:
        ticket = author_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        unrelated = Task.objects.create(ticket=ticket, session=session, phase="coding")
        held = completed_self_review(ticket, "hold")
        _replay()
        assert _coding_tasks(ticket) == [unrelated], "the in-flight sibling swallows the first mint"
        unrelated.claim(claimed_by="coder")

        unrelated.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        [rework] = Task.objects.filter(ticket=ticket, phase="coding", parent_task=held)
        assert str(HELD_FINDINGS[0]["summary"]) in rework.execution_reason
        assert not Task.objects.filter(ticket=ticket, phase="testing").exists()

    def test_a_hand_fix_completing_after_the_rework_was_cancelled_queues_a_fresh_rework(self) -> None:
        ticket = author_ticket()
        held = completed_self_review(ticket, "hold")
        _replay()
        [cancelled] = _coding_tasks(ticket)
        cancelled.fail(reason=f"{CANCELLED_PREFIX}operator stopped it", by_holder=False)
        hand_fix = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
        )
        hand_fix.claim(claimed_by="coder")

        hand_fix.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        [fresh] = Task.objects.filter(ticket=ticket, phase="coding", parent_task=held, status=Task.Status.PENDING)
        assert str(HELD_FINDINGS[0]["summary"]) in fresh.execution_reason
        fresh.fail(reason="the coder crashed", by_holder=False)
        _replay()
        _replay()
        assert Task.objects.filter(ticket=ticket, phase="coding", parent_task=held).count() == 2

    def test_a_shipping_completion_past_a_hold_does_not_ship_and_queues_the_rework(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        held = completed_self_review(ticket, "hold")
        session = Session.objects.create(ticket=ticket, agent_id="shipping")
        session.visit_phase("testing")
        session.visit_phase("reviewing")
        shipping = Task.objects.create(ticket=ticket, session=session, phase="shipping", status=Task.Status.COMPLETED)

        assert shipping._apply_phase_transition() is False

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert Task.objects.filter(ticket=ticket, phase="coding", parent_task=held).exists()
