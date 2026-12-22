"""Every pending ``DeferredQuestion`` is reachable by some automated resolver.

Before this, exactly one auto-drain existed and its ``dedupe_marker__startswith="repair-"``
filter reached few pending rows: most carried no marker at all, so nothing could key a
subject off them and they waited on a human, one at a time. These tests pin the three
things that closes:

* a subject derived from ``parked_task`` / a numeric ``session_id``, not just the marker;
* a registry where every pending row gets a decision from some resolver;
* an age backstop that records a state transition rather than letting a row sit silently.

The over-resolve guard is pinned throughout: a live or undeterminable subject is KEPT.
"""

import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import PendingPullRequest, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.provision.failure_question import record_provision_failure_question
from teatree.loop.question_drain import (
    DrainReport,
    Verdict,
    _settled_pr_subjects,
    drain_pending_questions,
    question_reachability,
)
from teatree.loop.tick_recovery import _reap_stale_task_claims
from tests._git_repo import make_git_repo, run_git
from tests._owner_channel import OWNER_DECISION, owner_card

STUCK_HALT_MARKER = "stuck-redispatch-halt:{pk}"


def _ticket(state: str = Ticket.State.WORK_STARTED) -> Ticket:
    return Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state)


def _pr_question(subject: str) -> DeferredQuestion:
    return DeferredQuestion.record(
        "May I publish this review comment?",
        card=replace(owner_card(AdminDecision.PUBLIC_POST), subject=subject),
    )


def _parked_question(*, ticket_state: str) -> DeferredQuestion:
    """A marker-less row correlated to its subject only by ``parked_task``."""
    ticket = _ticket(ticket_state)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
    return DeferredQuestion.record("How should this park proceed?", parked_task=task)


def _session_keyed_question(*, ticket_state: str) -> DeferredQuestion:
    """A marker-less row raised by a task of a ``Session``."""
    ticket = _ticket(ticket_state)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return DeferredQuestion.record("How should this session proceed?", task_session=session)


def _age(question: DeferredQuestion, *, days: int) -> None:
    DeferredQuestion.objects.filter(pk=question.pk).update(created_at=timezone.now() - timedelta(days=days))


def _part_way_up_the_ladder(question: DeferredQuestion, *, count: int, days_ago: int) -> None:
    """Stamp *count* escalations on *question*, the last of them *days_ago* old."""
    DeferredQuestion.objects.filter(pk=question.pk).update(
        escalation_count=count, escalated_at=timezone.now() - timedelta(days=days_ago)
    )
    question.refresh_from_db()


class TestOverlappingSweeps(TestCase):
    def test_a_replayed_subject_dismissal_counts_once(self) -> None:
        row = _parked_question(ticket_state=Ticket.State.MERGED)
        other = DeferredQuestion.objects.get(pk=row.pk)

        assert drain_pending_questions([row, other]) == DrainReport(drained=1, escalated=0)
        assert row.audits.filter(action="dismissed").count() == 1

    def test_an_owner_answer_wins_after_the_sweep_has_read_the_question(self) -> None:
        row = _parked_question(ticket_state=Ticket.State.MERGED)
        assert DeferredQuestion.consume(row.pk, answer="Done") is not None

        assert drain_pending_questions([row]) == DrainReport(drained=0, escalated=0)
        assert not row.audits.filter(action="dismissed").exists()

    def test_replayed_expiry_only_counts_the_committed_dismissal(self) -> None:
        row = DeferredQuestion.record("A real owner decision")
        _age(row, days=41)
        _part_way_up_the_ladder(row, count=3, days_ago=4)
        other = DeferredQuestion.objects.get(pk=row.pk)

        assert drain_pending_questions([row, other]) == DrainReport(drained=0, escalated=0, expired=1)
        assert row.audits.filter(action="dismissed").count() == 1

    def test_two_snapshots_of_the_same_escalation_window_advance_one_rung(self) -> None:
        row = DeferredQuestion.record("A real owner decision")
        _age(row, days=5)
        first, second = (DeferredQuestion.objects.get(pk=row.pk) for _ in range(2))

        assert drain_pending_questions([first, second]) == DrainReport(drained=0, escalated=1)
        row.refresh_from_db()
        assert row.escalation_count == row.audits.filter(action="escalated").count() == 1


class TestSubjectDerivedDrain(TestCase):
    def test_markerless_parked_question_drains_on_terminal_subject(self) -> None:
        # The headline: no dedupe_marker at all, so the repair-only filter never
        # selected it — the row waited on a human even though its ticket had merged.
        question = _parked_question(ticket_state=Ticket.State.MERGED)

        report = drain_pending_questions()

        assert report.drained == 1
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        assert question.resolved_via == DeferredQuestion.ResolvedVia.STALE

    def test_markerless_parked_question_kept_on_live_subject(self) -> None:
        question = _parked_question(ticket_state=Ticket.State.WORK_STARTED)

        report = drain_pending_questions()

        assert report.drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_session_keyed_question_drains_on_terminal_subject(self) -> None:
        question = _session_keyed_question(ticket_state=Ticket.State.DELIVERED)

        assert drain_pending_questions().drained == 1
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED

    def test_session_keyed_question_kept_on_live_subject(self) -> None:
        question = _session_keyed_question(ticket_state=Ticket.State.CODED)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_harness_uuid_session_is_not_a_subject(self) -> None:
        # A harness session id is not a Session pk — deriving a subject from it would
        # drain a live owner question on a coincidence. Underivable ⇒ kept.
        question = DeferredQuestion.record("A real owner decision", session_id="a0e4ab27-26ec-41bc-bb72-2a140141762f")

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_a_row_whose_task_session_is_gone_is_kept(self) -> None:
        session = Session.objects.create(ticket=_ticket(Ticket.State.MERGED), agent_id="coding")
        question = DeferredQuestion.record("A real owner decision", task_session=session)
        session.delete()

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_subjectless_question_is_never_drained(self) -> None:
        question = DeferredQuestion.record("Which colour should the button be?")

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_drain_is_idempotent(self) -> None:
        _parked_question(ticket_state=Ticket.State.MERGED)

        assert drain_pending_questions().drained == 1
        assert drain_pending_questions().drained == 0

    def test_an_empty_backlog_is_a_no_op(self) -> None:
        assert drain_pending_questions() == DrainReport(drained=0, escalated=0)

    def test_escalating_a_row_a_concurrent_answer_resolved_is_not_counted(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        DeferredQuestion.consume(question.pk, answer="answered first")

        assert question.mark_escalated("too late") is False


class TestReachability(TestCase):
    def test_an_empty_backlog_reports_nothing(self) -> None:
        assert question_reachability() == []

    def test_a_derivable_subject_is_reachable_by_a_subject_resolver(self) -> None:
        # On main a marker-less row was reachable by NO resolver; the reachability
        # report is what makes that measurable instead of anecdotal.
        parked = _parked_question(ticket_state=Ticket.State.WORK_STARTED)
        session_keyed = _session_keyed_question(ticket_state=Ticket.State.WORK_STARTED)

        by_id = {reach.question_id: reach for reach in question_reachability()}

        assert by_id[parked.pk].has_subject
        assert by_id[parked.pk].decisions["subject_terminal"] == Verdict.KEEP
        assert by_id[session_keyed.pk].has_subject
        assert by_id[session_keyed.pk].decisions["subject_terminal"] == Verdict.KEEP

    def test_a_subjectless_row_reports_no_subject_but_still_reaches_the_backstop(self) -> None:
        question = DeferredQuestion.record("Which colour should the button be?")
        _age(question, days=9)

        reach = next(r for r in question_reachability() if r.question_id == question.pk)

        assert not reach.has_subject
        assert "subject_terminal" not in reach.decisions
        assert reach.decisions["age_ceiling"] == Verdict.ESCALATE

    def test_every_pending_row_is_reachable_by_some_resolver(self) -> None:
        _parked_question(ticket_state=Ticket.State.MERGED)
        _session_keyed_question(ticket_state=Ticket.State.WORK_STARTED)
        _age(DeferredQuestion.record("A stale owner decision"), days=30)

        unreachable = [reach.question_id for reach in question_reachability() if not reach.decisions]

        assert unreachable == []


class TestAgeBackstop(TestCase):
    def test_a_row_past_the_ceiling_is_escalated(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=5)

        report = drain_pending_questions()

        assert report.escalated == 1
        question.refresh_from_db()
        assert question.escalated_at is not None
        assert question.escalation_count == 1
        assert question.status == DeferredQuestion.STATUS_PENDING
        assert DeferredQuestionAudit.objects.filter(question=question, action="escalated").count() == 1

    def test_a_young_row_is_not_escalated(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=1)

        assert drain_pending_questions().escalated == 0
        question.refresh_from_db()
        assert question.escalated_at is None
        assert question.escalation_count == 0

    def test_escalation_is_rate_limited_to_one_per_window(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=5)

        assert drain_pending_questions().escalated == 1
        assert drain_pending_questions().escalated == 0
        question.refresh_from_db()
        assert question.escalation_count == 1

    def test_escalation_repeats_once_the_window_elapses(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=5)
        assert drain_pending_questions().escalated == 1
        DeferredQuestion.objects.filter(pk=question.pk).update(escalated_at=timezone.now() - timedelta(days=4))

        assert drain_pending_questions().escalated == 1
        question.refresh_from_db()
        assert question.escalation_count == 2

    def test_escalation_never_resolves_a_row(self) -> None:
        # An unresolved request is never silently dropped. The backstop
        # records a transition; it must never dismiss an owner question on age alone.
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=90)

        report = drain_pending_questions()

        assert report.drained == 0
        question.refresh_from_db()
        assert question.is_pending

    def test_a_drained_row_is_not_also_escalated(self) -> None:
        question = _parked_question(ticket_state=Ticket.State.MERGED)
        _age(question, days=30)

        report = drain_pending_questions()

        assert (report.drained, report.escalated) == (1, 0)

    def test_a_live_subject_past_the_ceiling_is_still_escalated(self) -> None:
        # KEEP is not an excuse to sit forever: the backstop runs on every row the
        # subject stage did not drain, including one it explicitly kept.
        question = _parked_question(ticket_state=Ticket.State.WORK_STARTED)
        _age(question, days=5)

        report = drain_pending_questions()

        assert (report.drained, report.escalated) == (0, 1)


class TestSweepCost(TestCase):
    def _sweep_queries(self) -> int:
        with CaptureQueriesContext(connection) as captured:
            drain_pending_questions()
        return len(captured.captured_queries)

    def test_the_sweep_cost_does_not_grow_with_the_backlog(self) -> None:
        # Everything one sweep needs — the subject index, the clock, the ceiling — is
        # resolved ONCE. Resolving the effective settings per row made a 40-deep backlog
        # cost 82 queries; it also re-read the clock per row, so the cutoff drifted
        # WITHIN a single sweep and two equally-old rows could decide differently.
        DeferredQuestion.record("Question 0")
        one_row = self._sweep_queries()

        for i in range(1, 20):
            DeferredQuestion.record(f"Question {i}")

        assert self._sweep_queries() == one_row


class TestTickWiring(TestCase):
    def test_the_tick_recovery_sweep_drives_the_drain(self) -> None:
        question = _parked_question(ticket_state=Ticket.State.MERGED)

        _reap_stale_task_claims()

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED


def _completed(ticket: Ticket, *, phase: str, parent: Task | None = None) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(
        ticket=ticket,
        session=session,
        phase=phase,
        status=Task.Status.COMPLETED,
        parent_task=parent,
    )


def _parked_on_a_completed_task(*, ticket_state: str = Ticket.State.WORK_STARTED) -> tuple[DeferredQuestion, Task]:
    """The real shape of a headless park: the task is ALREADY completed when it asks.

    ``Task._advance_ticket`` — where ``park_for_user_input`` runs — is reached only
    after ``complete()`` has stamped the task COMPLETED, so a resolver that read
    "parked task is completed" as staleness would drain every parked question on its
    first tick.
    """
    ticket = _ticket(ticket_state)
    task = _completed(ticket, phase="coding")
    return DeferredQuestion.record("How should this park proceed?", parked_task=task), task


def _pull_request(ticket: Ticket, *, state: str, iid: str = "1") -> None:
    PullRequest.objects.create(
        ticket=ticket,
        url=f"https://github.com/acme/repo/pull/{ticket.pk}{iid}",
        repo="acme/repo",
        iid=iid,
        state=state,
    )


class TestParkedLaneSupersession(TestCase):
    """A parked question the same lane has since re-run to completion is stale.

    Not "its task is completed" — every parked task is, by construction (see
    :func:`_parked_on_a_completed_task`). What makes the question moot is a LATER
    completed run of the same ``(ticket, phase)`` that did not itself park: the lane
    reached the end of that phase without ever needing the decision.
    """

    def test_a_relaunched_phase_that_completed_drains_the_park_with_an_audit(self) -> None:
        question, parked = _parked_on_a_completed_task()
        _completed(parked.ticket, phase="coding")

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        assert question.resolved_via == DeferredQuestion.ResolvedVia.STALE
        audit = DeferredQuestionAudit.objects.get(question=question)
        assert audit.action == "dismissed"
        assert "newer run" in audit.dismissed_reason

    def test_a_park_whose_lane_never_re_ran_is_kept(self) -> None:
        # The parked task IS the latest completed run of its lane: nothing has moved.
        question, _parked = _parked_on_a_completed_task()

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_a_newer_run_that_parked_too_is_the_lane_repeating_itself(self) -> None:
        question, parked = _parked_on_a_completed_task()
        later = _completed(parked.ticket, phase="coding")
        DeferredQuestion.record("And this one?", parked_task=later)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_the_answers_own_resume_does_not_supersede_the_question(self) -> None:
        # ``schedule_resume`` chains the continuation off the parked task. Counting it
        # as a re-run would let the drain race the very answer it is waiting for.
        question, parked = _parked_on_a_completed_task()
        _completed(parked.ticket, phase="coding", parent=parked)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_a_completed_run_of_a_different_phase_is_not_a_re_run(self) -> None:
        question, parked = _parked_on_a_completed_task()
        _completed(parked.ticket, phase="reviewing")

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING


class TestSettledPullRequestsDrain(TestCase):
    """A subject whose pull requests have all settled, on a ticket still reading live.

    A ticket sits at ``self_reviewed`` for weeks with its PR already merged, so the FSM
    state cannot prove what the PR can. This reads the narrower fact — and only ever
    adds a drain: an open PR, or no PR at all, decides nothing.
    """

    def test_a_merged_pr_on_a_non_terminal_ticket_drains_the_question(self) -> None:
        ticket = _ticket(Ticket.State.SELF_REVIEWED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        question = DeferredQuestion.record("Ship it?", task_session=session)
        _pull_request(ticket, state=PullRequest.State.MERGED)

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        assert "settled" in DeferredQuestionAudit.objects.get(question=question).dismissed_reason

    def test_one_open_pull_request_keeps_the_question(self) -> None:
        ticket = _ticket(Ticket.State.SELF_REVIEWED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        question = DeferredQuestion.record("Ship it?", task_session=session)
        _pull_request(ticket, state=PullRequest.State.MERGED, iid="1")
        _pull_request(ticket, state=PullRequest.State.OPEN, iid="2")

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_a_subject_with_no_pull_request_decides_nothing(self) -> None:
        # No PR row proves nothing about whether the work landed — the guard.
        ticket = _ticket(Ticket.State.SELF_REVIEWED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        question = DeferredQuestion.record("Ship it?", task_session=session)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_a_row_with_no_derivable_subject_is_untouched(self) -> None:
        question = DeferredQuestion.record("Which merge target?")

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING


class TestPrSubjectDrain(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.UNKNOWN))

    def test_unreadable_subject_does_not_inherit_the_recorded_closure(self) -> None:
        subject = "https://forge.example/reviews/7"
        question = _pr_question(subject)
        assert question is not None
        pr = PullRequest.objects.create(
            ticket=_ticket(Ticket.State.SELF_REVIEWED), url=subject, repo="example/repo", iid="7"
        )
        pr.mark_closed()
        pr.save(update_fields=["state"])

        assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 0

    def test_equivalent_review_url_retires_with_live_closure(self) -> None:
        subject = "http://www.github.com/acme/repo/pull/12/files"
        question = _pr_question(subject)
        assert question is not None
        pr = PullRequest.objects.create(
            ticket=_ticket(Ticket.State.SELF_REVIEWED),
            url="https://github.com/acme/repo/pull/12",
            repo="acme/repo",
            iid="12",
        )
        pr.mark_closed()
        pr.save(update_fields=["state"])

        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED):
            assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 1
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED

    def test_blank_subject_skips_the_pull_request_query(self) -> None:
        question = DeferredQuestion.record("Review it?", card=replace(owner_card(), subject="   "))

        with CaptureQueriesContext(connection) as queries:
            settled = _settled_pr_subjects([question])

        assert settled == {}
        assert len(queries) == 0

    def test_live_merge_closes_its_owner_card_even_while_the_local_row_is_open(self) -> None:
        url = "https://github.com/acme/repo/pull/12"
        question = _pr_question(url)
        assert question is not None
        assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 0

        ticket = _ticket(Ticket.State.SELF_REVIEWED)
        PullRequest.objects.create(ticket=ticket, url=url, repo="acme/repo", iid="12")
        assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 0
        question.refresh_from_db()
        assert question.is_pending

        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.MERGED):
            assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 1
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        assert question.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert url in question.dismissed_reason

    def test_closed_pr_closes_its_owner_card(self) -> None:
        url = "https://github.com/acme/repo/pull/13"
        question = _pr_question(url)
        assert question is not None
        ticket = _ticket(Ticket.State.SELF_REVIEWED)
        pr = PullRequest.objects.create(ticket=ticket, url=url, repo="acme/repo", iid="13")

        pr.mark_closed()
        pr.save(update_fields=["state"])

        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED):
            assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 1
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED

    def test_live_read_ignores_a_trailing_slash_on_the_card_link(self) -> None:
        url = "https://github.com/acme/repo/pull/14"
        question = _pr_question(f"{url}/")
        assert question is not None
        pr = PullRequest.objects.create(
            ticket=_ticket(Ticket.State.SELF_REVIEWED), url=f"{url}/", repo="acme/repo", iid="14"
        )
        pr.mark_closed()
        pr.save(update_fields=["state"])

        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED) as live:
            assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 1
        live.assert_called_once_with(url)
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED

    def test_an_open_variant_keeps_a_settled_subject_pending(self) -> None:
        url = "https://github.com/acme/repo/pull/15"
        question = _pr_question(url)
        assert question is not None
        closed = PullRequest.objects.create(
            ticket=_ticket(Ticket.State.SELF_REVIEWED), url=url, repo="acme/repo", iid="15"
        )
        closed.mark_closed()
        closed.save(update_fields=["state"])
        PullRequest.objects.create(
            ticket=_ticket(Ticket.State.SELF_REVIEWED), url=f"{url}/", repo="acme/repo", iid="15"
        )

        assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 0
        question.refresh_from_db()
        assert question.is_pending


class TestTheAgeLadderTerminates(TestCase):
    """The ceiling ends the row rather than re-asking about it forever.

    ``_age_ceiling`` suppressed re-escalation only while the last stamp was newer than
    the same cutoff, so once THAT stamp aged past the ceiling the row escalated again —
    every ceiling period, with no terminal state.
    """

    def test_a_row_at_the_escalation_bound_is_drained_stale(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=41)
        _part_way_up_the_ladder(question, count=3, days_ago=4)

        report = drain_pending_questions()

        assert (report.escalated, report.expired) == (0, 1)
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        assert question.resolved_via == DeferredQuestion.ResolvedVia.STALE
        audit = DeferredQuestionAudit.objects.get(question=question, action="dismissed")
        assert audit.resolver_id == "age_ceiling"
        assert "3 escalations" in audit.dismissed_reason

    def test_the_ladder_escalates_to_the_bound_then_drains_once(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=41)

        for _ in range(4):
            drain_pending_questions()
            DeferredQuestion.objects.filter(pk=question.pk).update(escalated_at=timezone.now() - timedelta(days=4))

        assert DeferredQuestionAudit.objects.filter(question=question, action="escalated").count() == 3
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED

    def test_a_drained_row_is_never_escalated_again(self) -> None:
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=41)
        _part_way_up_the_ladder(question, count=3, days_ago=4)

        assert drain_pending_questions().expired == 1
        assert drain_pending_questions() == DrainReport(drained=0, escalated=0, expired=0)

    def test_a_row_at_the_bound_inside_the_window_is_left_alone(self) -> None:
        # The last escalation is what the owner is still answering; expiry waits it out.
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=41)
        _part_way_up_the_ladder(question, count=3, days_ago=0)

        assert drain_pending_questions() == DrainReport(drained=0, escalated=0, expired=0)
        question.refresh_from_db()
        assert question.is_pending

    def test_a_never_escalated_row_escalates_before_it_can_ever_drain(self) -> None:
        # Age ALONE never dismisses: however old the row, the owner is asked first.
        question = DeferredQuestion.record("A real owner decision")
        _age(question, days=90)

        report = drain_pending_questions()

        assert (report.escalated, report.expired) == (1, 0)
        question.refresh_from_db()
        assert question.is_pending


def _halt_question(ticket_pk: int) -> DeferredQuestion:
    """The shape a stuck-ticket halt question from an older build has.

    The subject lives in the dedupe marker alone: no session, no parked task.
    """
    return DeferredQuestion.record(
        f"Stuck ticket {ticket_pk} has no work in flight "
        "but re-dispatch is halted. How should it proceed — investigate, rework, or ignore?",
        dedupe_marker=STUCK_HALT_MARKER.format(pk=ticket_pk),
    )


def _attempt(ticket: Ticket, *, phase: str, exit_code: int) -> TaskAttempt:
    task = _completed(ticket, phase=phase)
    return TaskAttempt.objects.create(task=task, exit_code=exit_code, error="" if exit_code == 0 else "boom")


class TestHaltTriggerCleared(TestCase):
    """A halt question is reconciled against its OWN trigger, not just its subject state.

    Nine rows shared one dispatch-failure fingerprint; the fix landed, the tickets could
    dispatch again, and every one of those questions stayed pending — moot, and escalating
    on the age timer regardless.
    """

    def test_a_halt_question_drains_once_its_ticket_runs_a_phase_to_success(self) -> None:
        ticket = _ticket(Ticket.State.WORK_STARTED)
        _attempt(ticket, phase="coding", exit_code=1)
        question = _halt_question(ticket.pk)
        _attempt(ticket, phase="coding", exit_code=0)

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert question.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert "success" in DeferredQuestionAudit.objects.get(question=question).dismissed_reason

    def test_a_halt_question_whose_ticket_only_failed_since_is_kept(self) -> None:
        ticket = _ticket(Ticket.State.WORK_STARTED)
        question = _halt_question(ticket.pk)
        _attempt(ticket, phase="coding", exit_code=1)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.is_pending

    def test_a_success_predating_the_question_is_not_the_trigger_clearing(self) -> None:
        # The halt was raised AFTER that success, so it says nothing about the failure.
        ticket = _ticket(Ticket.State.WORK_STARTED)
        _attempt(ticket, phase="coding", exit_code=1)
        _attempt(ticket, phase="coding", exit_code=0)
        question = _halt_question(ticket.pk)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.is_pending

    def test_a_halt_question_on_a_terminal_ticket_drains(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        question = _halt_question(ticket.pk)

        assert drain_pending_questions().drained == 1
        question.refresh_from_db()
        assert "terminal" in DeferredQuestionAudit.objects.get(question=question).dismissed_reason

    def test_a_halt_question_on_a_live_ticket_that_never_recovered_is_kept(self) -> None:
        ticket = _ticket(Ticket.State.WORK_STARTED)
        question = _halt_question(ticket.pk)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.is_pending

    def test_a_halt_question_naming_an_unknown_ticket_is_kept(self) -> None:
        # Undeterminable ⇒ KEEP. Never drop a question on a guess.
        question = _halt_question(999999)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.is_pending

    def test_the_halt_resolver_reports_its_verdict_in_the_reachability_map(self) -> None:
        ticket = _ticket(Ticket.State.WORK_STARTED)
        _attempt(ticket, phase="coding", exit_code=1)
        question = _halt_question(ticket.pk)
        _attempt(ticket, phase="coding", exit_code=0)

        reach = next(r for r in question_reachability() if r.question_id == question.pk)

        assert reach.has_subject
        assert reach.decisions["halt_trigger_cleared"] == Verdict.DRAIN


class TestHaltAndStallNoticeExpiry(TestCase):
    def test_merged_and_superseded_subjects_drain_with_terminal_audit(self) -> None:
        merged = _ticket(Ticket.State.MERGED)
        ignored = _ticket(Ticket.State.IGNORED)
        notices = (
            _halt_question(merged.pk),
            DeferredQuestion.record("Repair-loop stall", dedupe_marker=f"repair-stall:{ignored.pk}:coding"),
        )

        assert drain_pending_questions().drained == 2
        for notice in notices:
            assert DeferredQuestionAudit.objects.get(question=notice).resolver_id == "subject_terminal"

    def test_closed_pull_request_drains_a_stall_notice(self) -> None:
        ticket = _ticket(Ticket.State.SELF_REVIEWED)
        _pull_request(ticket, state=PullRequest.State.CLOSED)
        notice = DeferredQuestion.record("Repair-loop stall", dedupe_marker=f"repair-stall:{ticket.pk}:coding")

        assert drain_pending_questions().drained == 1
        assert DeferredQuestionAudit.objects.get(question=notice).resolver_id == "pr_terminal"

    def test_both_live_notices_expire_at_the_age_bound_with_audit(self) -> None:
        first = _ticket()
        second = _ticket()
        notices = (
            _halt_question(first.pk),
            DeferredQuestion.record("Repair-loop stall", dedupe_marker=f"repair-stall:{second.pk}:coding"),
        )
        for notice in notices:
            _age(notice, days=41)
            _part_way_up_the_ladder(notice, count=3, days_ago=4)

        assert drain_pending_questions().expired == 2
        for notice in notices:
            audit = DeferredQuestionAudit.objects.get(question=notice, action="dismissed")
            assert audit.resolver_id == "age_ceiling"
            assert "3 escalations" in audit.dismissed_reason


class TestProvisionHealedDrain(TestCase):
    """A provision-failure question already mirrored is drained once its ticket provisions."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ticket = Ticket.objects.create(repos=["backend", "frontend"], state=Ticket.State.WORK_STARTED)
        self.question = record_provision_failure_question(self.ticket, "failed to create worktrees for: frontend")

    def _checkout(self, repo: str) -> None:
        path = make_git_repo(self.root / repo)
        Worktree.objects.create(ticket=self.ticket, repo_path=repo, branch="x", extra={"worktree_path": str(path)})

    def test_every_repo_checked_out_drains_it(self) -> None:
        self._checkout("backend")
        self._checkout("frontend")

        assert drain_pending_questions().drained == 1
        self.question.refresh_from_db()
        assert not self.question.is_pending
        assert DeferredQuestionAudit.objects.get(question=self.question).resolver_id == "provision_healed"

    def test_a_repo_still_missing_keeps_it(self) -> None:
        self._checkout("backend")

        assert drain_pending_questions().drained == 0
        self.question.refresh_from_db()
        assert self.question.is_pending

    def test_the_heal_resolver_reports_in_the_reachability_map(self) -> None:
        self._checkout("backend")
        self._checkout("frontend")

        reach = next(r for r in question_reachability() if r.question_id == self.question.pk)

        assert reach.decisions["provision_healed"] == Verdict.DRAIN


def _owner_question_on(state: str) -> tuple[DeferredQuestion, Ticket]:
    ticket = _ticket(state)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return DeferredQuestion.record("May I post it?", task_session=session, **OWNER_DECISION), ticket


class TestOwnerRowsDrainOnlyOnAFinishedSubject(TestCase):
    """PR_OPENED is settled for the factory but its review is still the owner's to decide."""

    def test_owner_row_with_pr_opened_subject_survives_sweep(self) -> None:
        question, ticket = _owner_question_on(Ticket.State.PR_OPENED)
        _pull_request(ticket, state=PullRequest.State.OPEN)

        assert drain_pending_questions().drained == 0
        question.refresh_from_db()
        assert question.is_pending

    def test_internal_row_with_pr_opened_subject_still_drains(self) -> None:
        question = _session_keyed_question(ticket_state=Ticket.State.PR_OPENED)

        assert drain_pending_questions().drained == 1
        question.refresh_from_db()
        assert not question.is_pending

    def test_owner_row_drains_once_its_subject_reaches_retro_recorded(self) -> None:
        question, ticket = _owner_question_on(Ticket.State.CODED)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.RETRO_RECORDED)

        assert drain_pending_questions().drained == 1
        audit = DeferredQuestionAudit.objects.get(question=question)
        assert audit.resolver_id == "subject_terminal"
        assert audit.dismissed_reason == "the subject ticket is retro_recorded"

    def test_the_owner_sweep_leaves_internal_rows_alone(self) -> None:
        internal = _session_keyed_question(ticket_state=Ticket.State.MERGED)
        owner, ticket = _owner_question_on(Ticket.State.CODED)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)

        assert drain_pending_questions(DeferredQuestion.owner_pending()).drained == 1
        internal.refresh_from_db()
        owner.refresh_from_db()
        assert (internal.is_pending, owner.is_pending) == (True, False)


class TestPendingPrLandedDrain(TestCase):
    """``pending_pr_landed`` auto-closes a ``pending-pr-stuck`` card once its branch lands."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _repo_with_feature_branch(self) -> Path:
        origin = make_git_repo(self.root / "origin", bare=True)
        work = make_git_repo(self.root / "work")
        run_git(work, "remote", "add", "origin", str(origin))
        (work / "README.md").write_text("base\n")
        run_git(work, "add", "README.md")
        run_git(work, "commit", "-q", "-m", "chore: base")
        run_git(work, "push", "-q", "origin", "main")
        run_git(work, "fetch", "-q", "origin")
        run_git(work, "checkout", "-q", "-b", "feature")
        (work / "feature.py").write_text("value = 1\n")
        run_git(work, "add", "feature.py")
        run_git(work, "commit", "-q", "-m", "feat: the feature")
        return work

    def _pending_pr_question(self, row: PendingPullRequest) -> DeferredQuestion:
        return DeferredQuestion.record(
            "Should I keep trying to open this pull request?",
            card=replace(owner_card(AdminDecision.IRREVERSIBLE), subject=f"pending-pr:{row.pk}"),
        )

    def test_a_landed_branch_drains_naming_the_pending_pr_resolver(self) -> None:
        repo = self._repo_with_feature_branch()
        row = PendingPullRequest.objects.owe(repo_path=str(repo), branch="feature", reason="push pending")
        question = self._pending_pr_question(row)
        run_git(repo, "checkout", "-q", "main")
        run_git(repo, "merge", "-q", "--squash", "feature")
        run_git(repo, "commit", "-q", "-m", "feat: the feature (#1)")
        run_git(repo, "push", "-q", "origin", "main")
        run_git(repo, "fetch", "-q", "origin")

        assert drain_pending_questions([question]).drained == 1

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        audit = DeferredQuestionAudit.objects.get(question=question)
        assert audit.resolver_id == "pending_pr_landed"
        assert "feature" in audit.dismissed_reason

    def test_an_unmerged_branch_keeps_the_card_pending(self) -> None:
        repo = self._repo_with_feature_branch()
        row = PendingPullRequest.objects.owe(repo_path=str(repo), branch="feature", reason="push pending")
        question = self._pending_pr_question(row)

        assert drain_pending_questions([question]).drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_an_unresolvable_target_fails_closed_and_keeps_the_card_pending(self) -> None:
        """A git failure (here: no ``origin`` to resolve a target from) never discharges."""
        repo = self._repo_with_feature_branch()
        row = PendingPullRequest.objects.owe(repo_path=str(repo), branch="feature", reason="push pending")
        question = self._pending_pr_question(row)
        run_git(repo, "remote", "remove", "origin")

        assert drain_pending_questions([question]).drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_a_settled_obligation_with_no_row_decides_nothing(self) -> None:
        question = DeferredQuestion.record(
            "Should I keep trying to open this pull request?",
            card=replace(owner_card(AdminDecision.IRREVERSIBLE), subject="pending-pr:999999"),
        )

        assert drain_pending_questions([question]).drained == 0
        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING
