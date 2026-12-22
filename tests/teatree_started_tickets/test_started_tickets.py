import datetime as dt
import json
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
import pytest
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.box_probe.box_probe import State
from teatree.box_probe.box_probe_work import started_tickets_row
from teatree.cli.doctor.checks_stale_retro_recorded import check_stale_retro_recorded
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.gates.review_recordability_gate import unrecordable_review_refusal
from teatree.core.intake.budget import read_intake_budget, release_deadlocked_holder
from teatree.core.intake.fix_first import AUTHOR_STATE_PHASE
from teatree.core.modelkit.owner_decision import DIFFERS_PREFIX
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, HALT_STAMP, FailureKind
from teatree.core.models import (
    ImplementedIssueMarker,
    Loop,
    LoopLease,
    PullRequest,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.task_cancel_source import record_cancel
from teatree.core.models.ticket_review_admission import AdmissionFacts, read_admission_facts
from teatree.core.models.ticket_status import PR_OPEN_HOLD_KEY
from teatree.core.models.transition import TicketTransition
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.loop.drain import set_worker_quiescing
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.loop.slack_answer import card_discussion
from teatree.loop.tick_recovery import _reap_stale_task_claims
from teatree.loop.transient_requeue import escalation_marker
from teatree.started_tickets import asks, delivery, intake, ladder, phases, recovery, report
from teatree.started_tickets import dispatch as dispatch_module
from teatree.started_tickets import sweep as sweep_module
from teatree.started_tickets import verdict as verdict_module
from teatree.started_tickets.evidence import Answer as ForgeAnswer
from teatree.started_tickets.evidence import Finding, forge_finding
from teatree.started_tickets.ladder import ESCALATION_TAG
from teatree.started_tickets.review_preflight import review_states
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Context, Verdict
from tests._expedite_kit import expedite_rows

_OVERLAY = "t3-teatree"
_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/{}"
_DEFECT = "the review found a real defect in the diff"
_SDK_TIMEOUT = "control request timeout: the SDK did not answer within 600 seconds"
_BILLINGAPI_SLUG = "example-group/tooling/billingapi"
_BILLINGAPI_MR = f"https://gitlab.com/{_BILLINGAPI_SLUG}/-/merge_requests/{{}}"
_HEAD = "a" * 40
_TRANSACTION_OR_WRITE_SQL = re.compile(r"^(SAVEPOINT|RELEASE|ROLLBACK|BEGIN|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="the fixture ticket's plan"),
    integration_seams=AdequacySection(none_reason="a fixture ticket touches no seam"),
    edge_cases=AdequacySection(none_reason="a fixture ticket has no edge cases"),
    test_strategy=AdequacySection(content="the test that builds this fixture"),
    acceptance_criteria=AdequacySection(none_reason="the fixture declares no acceptance criteria"),
)


def _ago(hours: float) -> dt.datetime:
    return timezone.now() - dt.timedelta(hours=hours)


def _started(number: int, *, state: str = Ticket.State.WORK_STARTED, idle_hours: float = 48) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=state,
        overlay=_OVERLAY,
        issue_url=_ISSUE.format(number),
        short_description="The widget rollout plan",
    )
    if state != Ticket.State.WORK_STARTED:
        PlanArtifact.record(ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)
    transition = TicketTransition.objects.create(ticket=ticket, from_state="scoped", to_state=state)
    TicketTransition.objects.filter(pk=transition.pk).update(created_at=_ago(idle_hours))
    return ticket


def _failed(ticket: Ticket, phase: str, *, error: str = _DEFECT, hours_ago: float = 48) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    task = Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.FAILED)
    attempt = TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=error)
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=_ago(hours_ago))
    return task


def _fail_the_investigation(ticket: Ticket, *, error: str = _DEFECT) -> None:
    [debugging] = ticket.tasks.filter(phase="debugging", status__in=Task.Status.active())
    TaskAttempt.objects.create(task=debugging, ended_at=timezone.now(), exit_code=1, error=error)
    Task.objects.filter(pk=debugging.pk).update(status=Task.Status.FAILED)


def _reviewer(number: int, *, reviewed_sha: str = "") -> Ticket:
    return Ticket.objects.create(
        role=Ticket.Role.REVIEWER,
        overlay=_OVERLAY,
        issue_url=_BILLINGAPI_MR.format(number),
        extra={"reviewed_sha": reviewed_sha} if reviewed_sha else {},
    )


def _headless_failed_review(number: int, *, claim_attempts: int | None, hours_ago: float = 3) -> Ticket:
    """A reviewer ticket with no recorded head whose only review failed, armed by a claim when *claim_attempts* is set."""
    ticket = _reviewer(number)
    task = _failed(ticket, "reviewing", hours_ago=hours_ago)
    if claim_attempts is not None:
        _claim(task, number, attempts=claim_attempts)
    return ticket


def _claim(task: Task, number: int, *, attempts: int, head: str = _HEAD) -> AutoReviewDispatch:
    return AutoReviewDispatch.objects.create(
        slug=_BILLINGAPI_SLUG,
        pr_id=number,
        head_sha=head,
        pr_url=_BILLINGAPI_MR.format(number),
        overlay=_OVERLAY,
        task=task,
        attempts=attempts,
        deadline=_ago(2),
    )


def _authors_pr(number: int) -> PullRequest:
    author = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        overlay=_OVERLAY,
        issue_url=_ISSUE.format(1000 + number),
        short_description="The widget rollout plan",
    )
    return PullRequest.objects.create(
        ticket=author, url=_BILLINGAPI_MR.format(number), repo=_BILLINGAPI_SLUG, iid=str(number)
    )


def _untouched_admission() -> AbstractContextManager[MagicMock]:
    """These tests are about the forge state and the write window; the admission reads an untouched merge request."""
    return patch("teatree.core.models.ticket_external_review.read_admission_facts", return_value=AdmissionFacts())


@contextmanager
def _forge_says(pr_state: str) -> Iterator[MagicMock]:
    with (
        patch(
            "teatree.core.models.ticket_external_review.get_resolver", return_value=lambda _ticket: pr_state
        ) as resolver,
        _untouched_admission(),
    ):
        yield resolver


def _reviews(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="reviewing").order_by("pk"))


def _forge_holds(answer: ForgeAnswer) -> AbstractContextManager[object]:
    return patch(
        "teatree.started_tickets.delivery.forge_finding", lambda _ticket: Finding("forge", answer, "in the test")
    )


def _forge_is_really_read() -> AbstractContextManager[object]:
    """The real finding, which asks no network of a ticket that has no issue."""
    return patch("teatree.started_tickets.delivery.forge_finding", forge_finding)


def _outcome_of(ticket: Ticket) -> sweep_module.Outcome:
    [outcome] = [o for o in sweep() if o.ticket == ticket.pk]
    return outcome


def _exhausted(scanner: IssueIntakeScanner) -> bool:
    return scanner._budget_exhausted()


def _scanner(limit: int = 3) -> IssueIntakeScanner:
    return IssueIntakeScanner(host=MagicMock(spec=CodeHostBackend), overlay_name=_OVERLAY, max_concurrent=limit)


def _pending(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(status=Task.Status.PENDING))


def _cards_of(ticket: Ticket) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:"))


def _owner_questions() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION).order_by("pk"))


def _past_deadline(question: DeferredQuestion) -> None:
    """A card an admin was shown a day ago: only a posted card takes its default."""
    DeferredQuestion.objects.filter(pk=question.pk).update(created_at=_ago(25), slack_ts="1700000000.000001")


def _classify_failing_on(ticket: Ticket) -> AbstractContextManager[MagicMock]:
    real = verdict_module.classify

    def classify(candidate: Ticket, ctx: Context) -> Verdict | None:
        if candidate.pk == ticket.pk:
            msg = "boom"
            raise RuntimeError(msg)
        return real(candidate, ctx)

    return patch.object(verdict_module, "classify", side_effect=classify)


def _remote_answering_for(ticket: Ticket) -> AbstractContextManager[MagicMock]:
    real = verdict_module.classify

    def classify(candidate: Ticket, ctx: Context) -> Verdict | None:
        if candidate.pk == ticket.pk:
            ctx.remote_read.add(candidate.pk)
        return real(candidate, ctx)

    return patch.object(verdict_module, "classify", side_effect=classify)


def _reset_failing_once_the_remote_answered(ticket: Ticket) -> AbstractContextManager[MagicMock]:
    real = recovery.reset_completed

    def reset_completed(candidate: Ticket, *, remote_readable: bool = False) -> None:
        if candidate.pk == ticket.pk and remote_readable:
            msg = "reset failed"
            raise RuntimeError(msg)
        real(candidate, remote_readable=remote_readable)

    return patch.object(recovery, "reset_completed", side_effect=reset_completed)


class TestAnIdleStartedTicketIsChasedBeforeIntake(TestCase):
    def test_it_gets_its_next_phase_before_any_new_issue_is_claimed(self) -> None:
        ticket = _started(111)
        DeferredQuestion.record(
            "parked forever by core",
            dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}",
        ).mark_stale("drained")
        scanner = _scanner()

        assert _exhausted(scanner) is True
        assert intake.assess(_OVERLAY, 3).moves_on_first == (ticket.issue_url,)

        _reap_stale_task_claims()

        assert [task.phase for task in _pending(ticket)] == ["planning"]
        assert _exhausted(scanner) is False

    def test_the_oldest_idle_ticket_is_chased_first(self) -> None:
        newer = _started(2, idle_hours=5)
        older = _started(1, idle_hours=50)

        outcomes = sweep()

        assert [o.ticket for o in outcomes if o.action.startswith("scheduled")] == [older.pk, newer.pk]

    def test_inside_the_idle_grace_nothing_is_scheduled_and_the_ticket_still_goes_before_new_intake(self) -> None:
        ticket = _started(3, idle_hours=1)

        _reap_stale_task_claims()

        assert _pending(ticket) == []
        assert _exhausted(_scanner()) is True

    def _off_phase_failure(self, number: int, phase: str, *, halted: bool) -> Ticket:
        ticket = _started(number, state=Ticket.State.CODED)
        task = _failed(
            ticket, phase, error="Traceback (most recent call last): RuntimeError: agent exited", hours_ago=0.5
        )
        if halted:
            Task.objects.filter(pk=task.pk).update(execution_reason=f"review it\n{HALT_STAMP}")
        return ticket

    def test_a_halted_run_of_another_phase_is_acted_on_without_the_idle_grace(self) -> None:
        ticket = self._off_phase_failure(7, "reviewing", halted=True)

        verdict = verdict_module.classify(ticket, Context.build())

        assert verdict is not None
        assert verdict.phase == "testing"
        assert verdict.actionable

    def test_a_run_core_still_retries_or_off_the_ladder_waits_out_the_idle_grace(self) -> None:
        retried = self._off_phase_failure(8, "reviewing", halted=False)
        e2e = self._off_phase_failure(9, "e2e", halted=True)

        for ticket in (retried, e2e):
            verdict = verdict_module.classify(ticket, Context.build())
            assert verdict is not None
            assert not verdict.actionable

    def test_a_quiescing_worker_mints_nothing(self) -> None:
        ticket = _started(4)
        set_worker_quiescing(value=True)

        _reap_stale_task_claims()

        assert _pending(ticket) == []

    def test_a_quiescing_worker_says_why_it_minted_nothing(self) -> None:
        ticket = _started(5)
        set_worker_quiescing(value=True)

        [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        assert outcome.action.startswith("none: claims are not admitted")
        assert _pending(ticket) == []


class TestAHaltIsInvestigatedOnceThenAsked(TestCase):
    def _halt(
        self, ticket: Ticket, *, state: str = Ticket.State.CODED, phase: str = "testing", error: str = _DEFECT
    ) -> Task:
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
        Ticket.objects.filter(pk=ticket.pk).update(state=state)
        _failed(ticket, phase, hours_ago=0, error=error)
        failed = _failed(ticket, phase, hours_ago=0, error=error)
        sweep()
        ticket.refresh_from_db()
        return failed

    def _halt_card(self, number: int, *, error: str = _DEFECT) -> tuple[Ticket, DeferredQuestion]:
        ticket = _started(number, state=Ticket.State.CODED)
        self._halt(ticket, error=error)
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert _owner_questions() == []
        _fail_the_investigation(ticket, error=error)
        sweep()
        ticket.refresh_from_db()
        [question] = _owner_questions()
        return ticket, question

    def test_a_halt_keeps_the_work_and_claim_while_it_is_investigated_and_asked(self) -> None:
        ticket = _started(354, state=Ticket.State.CODED)
        worktree = Worktree.objects.create(
            ticket=ticket, repo_path="/tmp/kept-repo", extra={"worktree_path": "/tmp/kept-checkout"}, branch="kept-work"
        )
        marker = ImplementedIssueMarker.objects.create(issue_url=ticket.issue_url, overlay=_OVERLAY, ticket=ticket)
        plan = PlanArtifact.objects.filter(ticket=ticket).values().get()
        marker.refresh_from_db()
        claim_state = marker.state
        self._halt(ticket)
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        _fail_the_investigation(ticket)
        sweep()

        ticket.refresh_from_db()
        [question] = _owner_questions()
        assert ticket.state == Ticket.State.CODED
        assert _pending(ticket) == []
        assert ticket.tasks.filter(phase="coding").count() == 0
        assert ticket.tasks.filter(phase="planning").count() == 0
        assert worktree == Worktree.objects.get(pk=worktree.pk)
        worktree.refresh_from_db()
        assert (worktree.branch, worktree.extra["worktree_path"]) == ("kept-work", "/tmp/kept-checkout")
        assert PlanArtifact.objects.filter(ticket=ticket).values().get() == plan
        marker.refresh_from_db()
        assert marker.state == claim_state
        assert marker.state not in ImplementedIssueMarker.State.terminal()
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict.kind == verdict_module.Kind.WAITING
        assert verdict.on_person
        assert "ran a debugging task on testing, and it could not decide what to do:" in question.evidence["quoted"]
        assert "Its branch, plan and attempts are kept." in question.evidence["quoted"]
        assert "I bump this card until you answer" in question.evidence["if_unanswered"]

    def test_a_long_failure_keeps_the_card_and_the_owners_replan_context(self) -> None:
        failure = "The review found " + "a repeated defect " * 40 + "and needs a smaller migration"
        ticket, question = self._halt_card(356, error=failure)
        assert "Its branch, plan and attempts are kept." in question.evidence["quoted"]
        assert "and needs a smaller migration" in question.evidence["failure"]
        question.apply_answer("rework: keep this context", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        sweep()
        [planning] = _pending(ticket)
        assert "and needs a smaller migration" in planning.execution_reason

    def test_two_re_runs_for_one_attempt_are_one_round(self) -> None:
        ticket = _started(355, state=Ticket.State.CODED)
        stale = Ticket.objects.get(pk=ticket.pk)
        failed = self._halt(ticket, error=_SDK_TIMEOUT)
        [rerun] = _pending(ticket)
        assert rerun.phase == "testing"
        assert re.search(r"source='halt reason'[^\n]*\nHalt: [^\n]*" + re.escape(_SDK_TIMEOUT), rerun.execution_reason)
        count = ticket.tasks.count()
        verdict = Verdict(
            stale, verdict_module.Kind.HALTED, _SDK_TIMEOUT, "testing", anchor_pk=failed.attempts.latest("pk").pk
        )
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)

        ladder.on_halt(verdict)

        ticket.refresh_from_db()
        assert ticket.tasks.count() == count
        assert len(ticket.extra["factory_started_ticket_rounds"]) == 1
        assert _owner_questions() == []

    def test_each_halted_phase_has_its_own_re_run(self) -> None:
        ticket = _started(358, state=Ticket.State.CODED)
        self._halt(ticket, error=_SDK_TIMEOUT)
        self._halt(ticket, state=Ticket.State.TESTED, phase="reviewing", error=_SDK_TIMEOUT)

        assert [task.phase for task in _pending(ticket)] == ["reviewing"]
        assert sorted(row["phase"] for row in ticket.extra["factory_started_ticket_rounds"]) == ["reviewing", "testing"]
        assert _owner_questions() == []

    def test_a_halt_card_past_its_deadline_takes_no_default_and_the_ticket_stays_stopped(self) -> None:
        ticket, question = self._halt_card(359)
        _past_deadline(question)
        assert _pending(ticket) == []

        sweep()

        question.refresh_from_db()
        assert (question.answered_at, question.answer_text) == (None, "")
        assert _pending(ticket) == []

    def test_a_halt_card_never_posted_gets_no_default_at_its_deadline(self) -> None:
        ticket, question = self._halt_card(362)
        DeferredQuestion.objects.filter(pk=question.pk).update(created_at=_ago(25), slack_ts="")

        sweep()

        question.refresh_from_db()
        assert (question.answered_at, question.answer_text) == (None, "")
        assert _pending(ticket) == []

    def test_a_ticket_waiting_on_its_halt_card_fills_no_slot_and_holds_no_intake(self) -> None:
        ticket, _ = self._halt_card(360)
        ImplementedIssueMarker.objects.create(issue_url=ticket.issue_url, overlay=_OVERLAY, ticket=ticket)
        assert not _exhausted(_scanner(limit=1))
        assert read_intake_budget(_OVERLAY, 1).holders == ()
        assert intake.started_work_holds_intake(_OVERLAY, 1) == ""

    def test_dismissing_a_halt_card_keeps_the_ticket_stopped_without_a_second_card(self) -> None:
        ticket, question = self._halt_card(361)
        DeferredQuestion.consume(question.pk, dismissed_reason="the owner dismissed it")

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("halted")
        assert _pending(ticket) == []
        assert len(_owner_questions()) == 1

    def test_a_halt_card_dismissed_a_day_ago_is_asked_again_so_the_stopped_ticket_stays_chased(self) -> None:
        ticket, question = self._halt_card(363)
        DeferredQuestion.consume(question.pk, dismissed_reason="the owner dismissed it")
        DeferredQuestion.objects.filter(pk=question.pk).update(dismissed_at=_ago(25))

        outcome = _outcome_of(ticket)

        assert not outcome.action.startswith("halted")
        assert [row.dedupe_marker for row in _owner_questions() if row.is_pending] == [question.dedupe_marker]
        assert len(_owner_questions()) == 2

    def test_owner_rework_replans_with_failure_and_reply_and_starts_a_new_episode(self) -> None:
        ticket, question = self._halt_card(362)
        question.apply_answer("rework: split the migration", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        sweep()
        [planning] = _pending(ticket)
        assert "split the migration" in planning.execution_reason
        assert _DEFECT in planning.execution_reason
        self._halt(ticket)
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert len(_owner_questions()) == 1

    def test_explicit_ignore_still_declines_the_issue(self) -> None:
        ticket, question = self._halt_card(363)
        question.apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        sweep()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url).state == "declined"

    def _ignored_by(self, number: int, giver: str) -> Ticket:
        ticket, question = self._halt_card(number)
        question.apply_answer("ignore", resolved_via=giver)
        sweep()
        ticket.refresh_from_db()
        return ticket

    def test_an_ignore_an_agent_gave_never_retires_the_ticket(self) -> None:
        ticket = self._ignored_by(371, DeferredQuestion.ResolvedVia.AGENT)
        assert ticket.state != Ticket.State.IGNORED
        assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url, state="declined").exists()

    def test_an_ignore_a_policy_gave_never_retires_the_ticket(self) -> None:
        ticket = self._ignored_by(372, DeferredQuestion.ResolvedVia.POLICY)
        assert ticket.state != Ticket.State.IGNORED
        assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url, state="declined").exists()

    def test_an_ignore_reused_from_an_admins_own_earlier_answer_still_retires_the_ticket(self) -> None:
        ticket, question = self._halt_card(374)
        earlier = DeferredQuestion.record("An earlier card on the same halt")
        earlier.apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        question.apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.AGENT)
        DeferredQuestionAudit.objects.create(
            question=question, action="answered", answer_text="ignore", resolver_id=f"fingerprint:{earlier.pk}"
        )
        sweep()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED


class TestTheOwnerIsNotAskedTheSameHaltTwice(TestCase):
    """The owner chose investigate once: the same halt on the same ticket is not asked again."""

    def _halt(self, ticket: Ticket, *, error: str = _DEFECT, rounds: int = 3) -> None:
        for _ in range(rounds):
            ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
            Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.CODED)
            _failed(ticket, "testing", hours_ago=0, error=error)
            _failed(ticket, "testing", hours_ago=0, error=error)
            sweep()
            ticket.refresh_from_db()

    def _card(self, number: int) -> tuple[Ticket, DeferredQuestion]:
        ticket = _started(number, state=Ticket.State.CODED)
        self._halt(ticket, rounds=1)
        _fail_the_investigation(ticket)
        sweep()
        [card] = _owner_questions()
        return ticket, card

    def _answered_card(self, number: int) -> tuple[Ticket, DeferredQuestion]:
        ticket, first = self._card(number)
        assert first.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        sweep()
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        return ticket, first

    def _halted_again(self, ticket: Ticket) -> None:
        self._halt(ticket, rounds=1)
        _fail_the_investigation(ticket)
        sweep()

    def _asks(self, ticket: Ticket) -> list[DeferredQuestion]:
        return list(
            DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:").order_by("pk")
        )

    def test_the_same_halt_takes_the_earlier_answer_and_is_not_asked(self) -> None:
        ticket, first = self._answered_card(381)

        self._halted_again(ticket)

        repeat = self._asks(ticket)[-1]
        assert repeat.pk != first.pk
        assert not DeferredQuestion.owner_pending().exists()
        assert (repeat.answer_text, repeat.resolved_via) == ("investigate", DeferredQuestion.ResolvedVia.AGENT)
        assert repeat.audits.filter(resolver_id=f"fingerprint:{first.pk}").exists()
        sweep()  # the next tick applies the answer through the same applier as an owner's own answer
        assert "debugging" in [task.phase for task in _pending(ticket)]
        assert "planning" not in [task.phase for task in _pending(ticket)]

    def test_an_answer_given_before_cards_had_a_repeat_key_is_reused_too(self) -> None:
        ticket, first = self._answered_card(384)
        # Recorded before the key existed, its failure only in its failure text.
        first.evidence = {k: v for k, v in first.evidence.items() if k not in {"repeat_key", "material"}}
        first.save(update_fields=["evidence"])
        assert "Failure fingerprint:" in first.evidence["failure"]

        self._halted_again(ticket)

        repeat = self._asks(ticket)[-1]
        assert repeat.pk != first.pk
        assert not DeferredQuestion.owner_pending().exists()
        assert repeat.audits.filter(resolver_id=f"fingerprint:{first.pk}").exists()

    def test_a_free_text_reply_applies_the_earlier_answer_and_queues_no_replan(self) -> None:
        ticket, _first = self._answered_card(382)
        self._halt(ticket, error="the suite failed on a different assertion this time")
        second = self._asks(ticket)[-1]
        assert second.is_pending
        assert second.evidence["why"].startswith(DIFFERS_PREFIX)
        assert "you answered 'investigate'" in second.evidence["why"]

        assert second.apply_answer(
            "please read my earlier answer first", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
        sweep()

        phases_now = [task.phase for task in _pending(ticket)]
        assert phases_now == ["debugging"], phases_now

    def test_a_free_text_reply_with_no_earlier_answer_goes_to_the_coordinator(self) -> None:
        ticket, card = self._card(383)
        DeferredQuestion.objects.filter(pk=card.pk).update(slack_channel="D0OWNER", slack_ts="1794423000.000100")
        card.refresh_from_db()
        assert card.apply_answer("why is this still failing?", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)

        sweep()

        card.refresh_from_db()
        assert _pending(ticket) == []
        assert card.applied_at is not None
        handed = Task.objects.get(pk=card.evidence["started_ticket_reply_to_coordinator"])
        assert handed.phase == "coordinating"
        assert "why is this still failing?" in handed.execution_reason

    def _replied_card(self, number: int) -> tuple[Ticket, DeferredQuestion]:
        ticket, card = self._card(number)
        DeferredQuestion.objects.filter(pk=card.pk).update(slack_channel="D0OWNER", slack_ts="1794423001.000100")
        card.refresh_from_db()
        assert card.apply_answer("why is this still failing?", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
        return ticket, card

    def test_a_reply_no_coordinator_can_take_is_named_and_the_other_tickets_are_still_scheduled(self) -> None:
        ticket, card = self._replied_card(385)
        healthy = _started(386, idle_hours=50)

        with patch.object(card_discussion, "hand_or_start_coordinator", side_effect=RuntimeError("no coordinator")):
            outcomes = sweep()

        by_ticket = {outcome.ticket: outcome for outcome in outcomes}
        assert by_ticket[healthy.pk].action.startswith("scheduled planning")
        assert by_ticket[ticket.pk].action == "error: RuntimeError: no coordinator"
        card.refresh_from_db()
        assert card.applied_at is None

    def test_a_reply_whose_eligibility_read_fails_is_named_once_and_its_ticket_waits_for_the_next_tick(self) -> None:
        ticket, card = self._replied_card(385)
        healthy = _started(386, idle_hours=50)

        with patch.object(sweep_module, "_answerable", side_effect=RuntimeError("eligibility read failed")):
            outcomes = sweep()

        assert [o.action for o in outcomes if o.ticket == ticket.pk] == ["error: RuntimeError: eligibility read failed"]
        assert next(o for o in outcomes if o.ticket == healthy.pk).action.startswith("scheduled planning")
        card.refresh_from_db()
        assert card.applied_at is None


class TestOwnerAnswersAreActedOn(TestCase):
    def _asked(self, number: int) -> tuple[Ticket, DeferredQuestion]:
        ticket = _started(number, state=Ticket.State.PLAN_RECORDED)
        ticket.merge_extra(
            set_keys={
                "factory_started_ticket_anchor": {"phase": "coding", "at": _ago(72).isoformat(), "via": "escalation"}
            }
        )
        question = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=0, problem=_DEFECT, now=timezone.now())
        return ticket, question

    def test_rework_re_plans_with_the_answer_as_input(self) -> None:
        ticket, question = self._asked(10)
        question.apply_answer("rework: split the migration out first", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        [planning] = _pending(ticket)
        assert planning.phase == "planning"
        assert "split the migration out first" in planning.execution_reason

    def test_no_answer_investigates_the_failure(self) -> None:
        ticket, question = self._asked(19)
        assert asks.DEFAULT_ANSWER[asks.AskKind.HALT].value == "investigate"
        _past_deadline(question)
        sweep()
        question.refresh_from_db()
        assert question.dismissed_reason == "decided by the factory from the ticket's evidence"
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url, state="declined").exists()

    def test_a_legacy_policy_answer_on_a_halt_card_restarts_nothing(self) -> None:
        ticket, question = self._asked(20)
        # A legacy policy answer can arrive after its task-based budget was spent.
        for _ in range(3):
            failed = _failed(ticket, "coding")
            Task.objects.filter(pk=failed.pk).update(
                execution_reason=f"{ESCALATION_TAG} coding halted on the repair budget."
            )
        question.apply_answer("rework", resolved_via=DeferredQuestion.ResolvedVia.POLICY)
        sweep()
        assert _pending(ticket) == []

    def test_investigate_schedules_a_debugging_task(self) -> None:
        ticket, question = self._asked(11)
        question.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["debugging"]

    def test_a_legacy_core_halt_answered_ignore_is_finally_applied(self) -> None:
        ticket = _started(660)
        question = DeferredQuestion.record(
            "Stuck ticket — investigate, rework, or ignore?",
            dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}",
        )
        question.apply_answer(
            "Ignore: delivered through the coordinator.", resolved_via=DeferredQuestion.ResolvedVia.LOCAL
        )

        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    def test_ignore_declines_an_intake_marker_core_had_abandoned(self) -> None:
        ticket = _started(661)
        ImplementedIssueMarker.objects.create(
            issue_url=ticket.issue_url, overlay=_OVERLAY, ticket=ticket, state=ImplementedIssueMarker.State.ABANDONED
        )
        DeferredQuestion.record(
            "Stuck ticket — investigate, rework, or ignore?",
            dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}",
        ).apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url).state == "declined"

    def test_ignore_clears_the_expedited_flag_with_the_claim(self) -> None:
        ticket = _started(662)
        expedite_rows(Ticket.objects.filter(pk=ticket.pk))
        DeferredQuestion.record(
            "Stuck ticket — investigate, rework, or ignore?",
            dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}",
        ).apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        ticket.refresh_from_db()
        assert (ticket.state, ticket.due_now) == (Ticket.State.IGNORED, False)

    def test_ignore_declines_the_claim_still_in_flight_and_leaves_a_completed_one_completed(self) -> None:
        for number, state in enumerate(
            (ImplementedIssueMarker.State.TICKET_CREATED, ImplementedIssueMarker.State.COMPLETED), start=663
        ):
            with self.subTest(state=state):
                ticket = _started(number)
                ImplementedIssueMarker.objects.create(
                    issue_url=ticket.issue_url, overlay=_OVERLAY, ticket=ticket, state=state
                )
                DeferredQuestion.record(
                    "Stuck ticket — investigate, rework, or ignore?",
                    dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}",
                ).apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

                sweep()

                ticket.refresh_from_db()
                declined = ImplementedIssueMarker.State.DECLINED
                assert ticket.state == Ticket.State.IGNORED
                assert ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url).state == (
                    state if state == ImplementedIssueMarker.State.COMPLETED else declined
                )

    def test_an_answer_waits_while_the_worker_quiesces(self) -> None:
        ticket, question = self._asked(12)
        question.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        set_worker_quiescing(value=True)

        sweep()

        question.refresh_from_db()
        assert _pending(ticket) == []
        assert question.applied_at is None

        set_worker_quiescing(value=False)
        sweep()

        assert [task.phase for task in _pending(ticket)] == ["debugging"]

    def test_a_failed_action_leaves_the_answer_to_retry(self) -> None:
        ticket, question = self._asked(13)
        question.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        with patch.object(Ticket, "schedule_implementing", side_effect=RuntimeError("forge down")):
            [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        question.refresh_from_db()
        assert outcome.action.startswith("error: RuntimeError")
        assert question.applied_at is None

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["debugging"]

    def test_a_legacy_answer_overtaken_by_later_work_is_left_alone(self) -> None:
        ticket = _started(1006)
        question = DeferredQuestion.record(
            "Stuck ticket — investigate, rework, or ignore?",
            dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}",
        )
        question.apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        _failed(ticket, "planning", error="a later run", hours_ago=0)

        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_a_shared_answer_that_cannot_be_applied_is_named_only_on_the_tickets_not_already_handled(self) -> None:
        handled, asked = self._asked(40)
        other = _started(41, state=Ticket.State.TESTED)
        for subject in (handled, other):
            failed = _failed(subject, "reviewing", hours_ago=0)
            Task.objects.filter(pk=failed.pk).update(execution_reason=HALT_STAMP)
        shared = DeferredQuestion.record(_DEFECT, dedupe_marker=escalation_marker(failed))
        asked.apply_answer("rework: split the migration out first", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        shared.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        real = sweep_module._answerable

        def answerable(ticket: Ticket, question: DeferredQuestion) -> bool:
            if question.pk == shared.pk:
                msg = "eligibility read failed"
                raise RuntimeError(msg)
            return real(ticket, question)

        with patch.object(sweep_module, "_answerable", side_effect=answerable):
            outcomes = sweep()

        assert [o.action.startswith("error:") for o in outcomes if o.ticket == handled.pk] == [False]
        assert [o.action for o in outcomes if o.ticket == other.pk] == ["error: RuntimeError: eligibility read failed"]


class TestStartedTickets:
    @pytest.mark.django_db
    def test_a_core_repair_cap_is_investigated_at_once_through_the_recovery_entry_point(self) -> None:
        ticket = _started(359, state=Ticket.State.TESTED)
        failed = _failed(ticket, "reviewing", error="", hours_ago=0)
        core_halt = DeferredQuestion.record(
            "The reviewing phase hit the iteration cap (5/5).",
            dedupe_marker=f"repair-cap:{ticket.pk}:reviewing",
            task_session=failed.session,
            parked_task=failed,
        )

        _reap_stale_task_claims()

        core_halt.refresh_from_db()
        assert core_halt.dismissed_at is not None
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert _owner_questions() == []
        assert _outcome_of(ticket).kind == "busy"

    @pytest.mark.django_db
    @pytest.mark.parametrize("prefix", asks.CORE_HALT_PREFIXES)
    def test_a_core_repair_halt_is_investigated_without_asking_and_never_sent_back_to_coding(self, prefix: str) -> None:
        ticket = _started(360, state=Ticket.State.TESTED)
        failed = _failed(ticket, "reviewing", hours_ago=0)
        if prefix == "repair-halt:":
            Task.objects.filter(pk=failed.pk).update(execution_reason=HALT_STAMP)
            marker = escalation_marker(failed)
        else:
            marker = f"{prefix}{ticket.pk}" + ("" if prefix == "stuck-redispatch-halt:" else ":reviewing")
        core_halt = DeferredQuestion.record(
            _DEFECT, dedupe_marker=marker, task_session=failed.session, parked_task=failed
        )

        sweep()

        [debugging] = _pending(ticket)
        assert debugging.phase == "debugging"
        assert _DEFECT in debugging.execution_reason
        assert ticket.tasks.filter(phase__in=("planning", "coding")).count() == 0
        assert _owner_questions() == []
        core_halt.refresh_from_db()
        assert core_halt.dismissed_at is not None

    @pytest.mark.django_db
    def test_a_shared_core_halt_is_investigated_once_then_asked_without_a_new_attempt(self) -> None:
        ticket = _started(363, state=Ticket.State.TESTED)
        other = _started(364, state=Ticket.State.TESTED)
        for subject in (ticket, other):
            failed = _failed(subject, "reviewing", hours_ago=0)
            Task.objects.filter(pk=failed.pk).update(execution_reason=HALT_STAMP)
        other.schedule_review()
        question = DeferredQuestion.record(_DEFECT, dedupe_marker=escalation_marker(failed))

        sweep()

        [retry] = _pending(ticket)
        assert retry.phase == "debugging"
        question.refresh_from_db()
        assert question.is_pending

        retry.complete_with_attempt()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.PLAN_RECORDED)
        TaskAttempt.objects.filter(task__ticket=ticket).update(started_at=_ago(3))

        sweep()
        sweep()

        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:")
        assert card.is_pending
        assert _pending(ticket) == []
        assert ticket.tasks.filter(phase__in=("planning", "coding")).count() == 0
        assert ticket.tasks.filter(phase="debugging").count() == 1

    @pytest.mark.django_db
    def test_a_halt_report_and_a_refused_write_do_not_spend_the_investigation(self) -> None:
        ticket = _started(361, state=Ticket.State.TESTED)
        for _ in range(5):
            _failed(ticket, "reviewing", error="", hours_ago=0)

        [outcome] = sweep(dry_run=True)

        assert outcome.action == "would investigate: a debugging task on the failure, then ask the admin"
        assert _pending(ticket) == []
        assert _owner_questions() == []

        with patch.object(Ticket, "schedule_implementing", side_effect=RuntimeError("mint failed")):
            assert _outcome_of(ticket).action.startswith("error: RuntimeError")

        assert _pending(ticket) == []
        assert _owner_questions() == []
        assert _outcome_of(ticket).action.startswith("investigating:")
        assert [task.phase for task in _pending(ticket)] == ["debugging"]

    @pytest.mark.django_db
    def test_a_reviewer_halt_parks_internally_and_never_asks(self) -> None:
        ticket = _reviewer(362, reviewed_sha=_HEAD)
        _authors_pr(362)
        for _ in range(5):
            failed = _failed(ticket, "reviewing", error="", hours_ago=0)
        _claim(failed, 362, attempts=MAX_DISPATCH_ATTEMPTS)

        with _forge_says("open"):
            outcome = _outcome_of(ticket)

        assert outcome.action.startswith("parked"), outcome.action
        assert _pending(ticket) == []
        assert _owner_questions() == []


class TestReviewerForgeReadsStayOutsideTheWriteWindow(TransactionTestCase):
    def setUp(self) -> None:
        # TransactionTestCase flushes the migration-seeded loops between tests.
        Loop.objects.get_or_create(
            name="critic_retry",
            defaults={"script": "src/teatree/loops/x/loop.py", "delay_seconds": 60, "enabled": True},
        )

    def test_an_owner_halt_answer_reads_the_forge_before_its_transaction(self) -> None:
        for number, state in enumerate(("open", "merged", "closed", "unknown"), start=363):
            with self.subTest(state=state):
                ticket = _reviewer(number, reviewed_sha=_HEAD)
                for _ in range(3):
                    failed = _failed(ticket, "reviewing", hours_ago=0)
                    failed.execution_reason = f"{ESCALATION_TAG} reviewing halted on the repair budget."
                    failed.save(update_fields=["execution_reason"])
                question = DeferredQuestion.objects.create(
                    question=_DEFECT,
                    dedupe_marker=asks.ask_marker(ticket, asks.AskKind.HALT, failed.pk),
                    audience=DeferredQuestion.Audience.ADMIN_QUESTION,
                )
                question.apply_answer("resume", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
                reads: list[int] = []

                def read_pr_state(
                    subject: Ticket, *, current_state: str = state, observations: list[int] = reads
                ) -> str:
                    assert not connection.in_atomic_block, "forge read inside a transaction"
                    observations.append(subject.pk)
                    return current_state

                with (
                    patch("teatree.core.models.ticket_external_review.get_resolver", return_value=read_pr_state),
                    _untouched_admission(),
                ):
                    outcome = _outcome_of(ticket)

                question.refresh_from_db()
                ticket.refresh_from_db()
                assert reads == [ticket.pk], outcome.action
                assert question.applied_at is not None
                assert not outcome.action.startswith("error:")
                assert len(_pending(ticket)) == int(state == "open")
                if state in {"merged", "closed"}:
                    assert ticket.state == Ticket.State.IGNORED

    def test_a_reviewer_halt_reads_the_forge_before_it_parks(self) -> None:
        ticket = _reviewer(367, reviewed_sha=_HEAD)
        failed = _failed(ticket, "reviewing", hours_ago=0)
        DeferredQuestion.record(
            _DEFECT, dedupe_marker=f"repair-cap:{ticket.pk}:reviewing", task_session=failed.session, parked_task=failed
        )
        reads: list[int] = []

        def read_pr_state(subject: Ticket) -> str:
            assert not connection.in_atomic_block, "forge read inside a transaction"
            reads.append(subject.pk)
            return "open"

        with (
            patch("teatree.core.models.ticket_external_review.get_resolver", return_value=read_pr_state),
            _untouched_admission(),
        ):
            outcome = _outcome_of(ticket)

        assert reads == [ticket.pk], outcome.action
        assert outcome.action.startswith("parked"), outcome.action
        assert _pending(ticket) == []

    def test_a_declined_reviewer_resume_does_not_consume_the_halt(self) -> None:
        ticket = _reviewer(369, reviewed_sha=_HEAD)
        failed = _failed(ticket, "reviewing", hours_ago=0)
        verdict = Verdict(
            ticket, verdict_module.Kind.HALTED, _DEFECT, "reviewing", anchor_pk=failed.attempts.latest("pk").pk
        )
        with _forge_says("open"), patch.object(phases, "schedule", return_value=None):
            ladder.on_halt(verdict)
        ticket.refresh_from_db()
        assert verdict_module.Anchor.read(ticket) is None
        assert ticket.extra.get("factory_started_ticket_rounds", []) == []

    def test_a_resume_reason_is_saved_before_the_task_can_be_claimed(self) -> None:
        ticket = _started(370, state=Ticket.State.PLAN_RECORDED)
        question = DeferredQuestion.record("resume this failure?", dedupe_marker="resume-reason")
        committed_reasons: list[str] = []
        real_schedule = phases.schedule

        def schedule(subject: Ticket, phase: str) -> Task | None:
            task = real_schedule(subject, phase)
            transaction.on_commit(lambda: committed_reasons.append(Task.objects.get(pk=task.pk).execution_reason))
            return task

        with patch.object(phases, "schedule", side_effect=schedule):
            ladder.apply_answer(ticket, "resume: keep the failure context", phase="coding", source=question)
        assert len(committed_reasons) == 1
        assert "keep the failure context" in committed_reasons[0]

    def test_a_failed_forge_read_leaves_the_answer_to_retry(self) -> None:
        ticket = _reviewer(368, reviewed_sha=_HEAD)
        failed = _failed(ticket, "reviewing", hours_ago=0)
        question = DeferredQuestion.objects.create(
            question=_DEFECT,
            dedupe_marker=asks.ask_marker(ticket, asks.AskKind.HALT, failed.pk),
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        )
        question.apply_answer("resume", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        reads: list[int] = []

        def read_pr_state(subject: Ticket) -> str:
            assert not connection.in_atomic_block, "forge read inside a transaction"
            reads.append(subject.pk)
            if len(reads) == 1:
                message = "forge unavailable"
                raise RuntimeError(message)
            return "open"

        with (
            patch("teatree.core.models.ticket_external_review.get_resolver", return_value=read_pr_state),
            _untouched_admission(),
        ):
            assert _outcome_of(ticket).action.startswith("error: RuntimeError: forge unavailable")
            question.refresh_from_db()
            assert question.applied_at is None
            assert _pending(ticket) == []

            assert _outcome_of(ticket).action.startswith("resumed reviewing")

        question.refresh_from_db()
        assert question.applied_at is not None
        assert reads == [ticket.pk, ticket.pk]
        assert [task.phase for task in _pending(ticket)] == ["reviewing"]


class TestACancelledTicketIsDecidedFromItsEvidence(TestCase):
    def _cancelled(self, number: int, *, source: str = "owner", kind: str = "") -> Ticket:
        ticket = _started(number, state=Ticket.State.PLAN_RECORDED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.FAILED,
            failure_reason=f"{CANCELLED_PREFIX}until 2026-10-05",
            failure_kind=FailureKind.CANCELLED,
        )
        if source:
            TaskAttempt.objects.create(
                task=task,
                ended_at=timezone.now(),
                exit_code=1,
                error=task.failure_reason,
                result={"cancel_source": source} | ({"cancel_kind": kind} if kind else {}),
            )
        return ticket

    def test_a_cancel_that_said_stop_or_named_its_successor_retires_the_ticket_with_nothing_carried_on(self) -> None:
        for number, kind in enumerate(("stop", "replaced_by"), start=990):
            with self.subTest(kind=kind):
                ticket = self._cancelled(number, source="system", kind=kind)

                with _forge_holds(ForgeAnswer.NOTHING):
                    outcome = _outcome_of(ticket)

                ticket.refresh_from_db()
                assert outcome.action.startswith("settled the ticket as retired")
                assert ticket.state == Ticket.State.IGNORED
                assert ticket.extra[delivery.SETTLED_KEY]["as"] == "retired"
                assert ticket.tasks.filter(status__in=Task.Status.active()).count() == 0
                assert _owner_questions() == []
                marker = ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url)
                assert marker.state == ImplementedIssueMarker.State.DECLINED
                assert ticket not in verdict_module.started_tickets()

    def test_a_cancel_recorded_as_a_stop_is_settled_alike_in_the_report_the_preview_and_the_sweep(self) -> None:
        stopped = _started(993, state=Ticket.State.PLAN_RECORDED)
        task = Task.objects.create(
            ticket=stopped, session=Session.objects.create(ticket=stopped, agent_id="coding"), phase="coding"
        )
        record_cancel(task, "superseded by a newer self-improve ticket", source="system")
        replaced = self._cancelled(994, source="system", kind="replaced_by")

        assert report.idle_summary().tickets == ()
        with _forge_holds(ForgeAnswer.NOTHING):
            previews = {o.ticket: o.action for o in sweep(dry_run=True)}
            live = {o.ticket: o.action for o in sweep()}
        for ticket in (stopped, replaced):
            assert previews[ticket.pk].startswith("would settle the ticket as retired")
            assert live[ticket.pk].startswith("settled the ticket as retired")
            ticket.refresh_from_db()
            assert ticket.state == Ticket.State.IGNORED
        assert _owner_questions() == []

    def test_a_retired_ticket_loses_its_expedited_flag(self) -> None:
        ticket = self._cancelled(989, source="system", kind="stop")
        expedite_rows(Ticket.objects.filter(pk=ticket.pk))

        with _forge_holds(ForgeAnswer.NOTHING):
            sweep()

        ticket.refresh_from_db()
        assert (ticket.state, ticket.due_now) == (Ticket.State.IGNORED, False)

    def test_a_ticket_with_no_issue_whose_last_step_the_system_cancelled_is_retired(self) -> None:
        ticket = self._cancelled(995, source="system")
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="")

        with _forge_is_really_read():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.extra[delivery.SETTLED_KEY]["as"] == "retired"
        assert _owner_questions() == []

    def test_a_person_cancel_of_a_ticket_with_no_issue_is_asked_about_once_and_kept(self) -> None:
        for number, source in enumerate(("owner", ""), start=996):
            with self.subTest(source=source):
                ticket = self._cancelled(number, source=source)
                Ticket.objects.filter(pk=ticket.pk).update(issue_url="")

                first, second = _outcome_of(ticket), _outcome_of(ticket)

                ticket.refresh_from_db()
                assert first.action.startswith("asked the owner")
                assert ticket.state == Ticket.State.PLAN_RECORDED
                assert len(_cards_of(ticket)) == 1
                assert second.action.startswith("none")

    def test_a_system_cancel_of_a_ticket_with_no_issue_and_an_open_merge_request_is_resumed(self) -> None:
        ticket = self._cancelled(998, source="system")
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="")
        PullRequest.objects.create(
            ticket=ticket,
            url=_BILLINGAPI_MR.format(998),
            repo=_BILLINGAPI_SLUG,
            iid="998",
            state=PullRequest.State.OPEN,
        )

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("resumed coding")
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert [task.phase for task in _pending(ticket)] == ["coding"]

    def test_a_conversation_row_and_a_loop_anchor_are_never_retired_by_their_cancel(self) -> None:
        anchors = (
            "https://t3.invalid/factory/loop/issues/1#slack=standing/coordinating/t3-teatree/U1/conversation",
            "scanning-news://t3-teatree",
        )
        for number, anchor in enumerate(anchors, start=1001):
            with self.subTest(anchor=anchor):
                ticket = self._cancelled(number, source="system", kind="stop")
                Ticket.objects.filter(pk=ticket.pk).update(issue_url=anchor)

                sweep()

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.PLAN_RECORDED
                assert delivery.SETTLED_KEY not in ticket.extra

    def test_a_stopped_ticket_with_a_checkout_this_venue_cannot_read_is_kept_whatever_the_row_records(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        unreadable: dict[str, dict[str, object]] = {
            "its path is gone": {"extra": {"worktree_path": "/nonexistent/391/path"}, "branch": "kept"},
            "no branch is recorded": {"extra": {"worktree_path": str(tmp)}, "branch": ""},
            "a provisioned row records no path": {"extra": {}, "branch": "kept", "state": Worktree.State.PROVISIONED},
            "only its repo path records a path that is gone": {"repo_path": "/nonexistent/391/clone", "branch": "kept"},
        }
        for number, (case, fields) in enumerate(unreadable.items(), start=1010):
            with self.subTest(case=case):
                ticket = self._cancelled(number, source="system", kind="stop")
                Worktree.objects.create(ticket=ticket, overlay=_OVERLAY, **{"repo_path": "example-factory", **fields})

                sweep()

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.PLAN_RECORDED
                assert delivery.SETTLED_KEY not in ticket.extra
                assert len(_cards_of(ticket)) == 1

    def test_a_stopped_ticket_whose_only_row_is_a_checkout_not_made_yet_is_retired(self) -> None:
        ticket = self._cancelled(1020, source="system", kind="stop")
        Worktree.objects.create(ticket=ticket, overlay=_OVERLAY, repo_path="example-factory", branch="1020-new")

        with _forge_holds(ForgeAnswer.NOTHING):
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    def test_a_cancelled_step_that_cannot_be_scheduled_yields_intake_and_retries_when_due(self) -> None:
        ticket = self._cancelled(1030, source="system")
        with patch.object(phases, "schedule", return_value=None):
            _outcome_of(ticket)
            assert _exhausted(_scanner(limit=1))
            _outcome_of(ticket)
            assert not _exhausted(_scanner(limit=1))
        ticket.refresh_from_db()
        wait = ticket.active_wait()
        assert wait and "coding" in wait["reason"]
        with patch.object(timezone, "now", return_value=dt.datetime.fromisoformat(wait["until"])):
            _outcome_of(ticket)
        assert [task.phase for task in _pending(ticket)] == ["coding"]

    def test_a_system_cancel_on_open_work_is_resumed_at_once_without_a_card(self) -> None:
        ticket = self._cancelled(970, source="system")

        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert _owner_questions() == []
        assert [task.phase for task in _pending(ticket)] == ["coding"]
        assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url, state="declined").exists()

    def test_a_person_cancel_asks_once_and_takes_no_default_after_silence(self) -> None:
        for number, source in enumerate(("owner", "agent", "", "unknown"), start=971):
            with self.subTest(source=source):
                ticket = self._cancelled(number, source=source)
                sweep()
                [ask] = DeferredQuestion.pending().filter(dedupe_marker__startswith=f"factory-ask:{ticket.pk}:cancel:")
                assert "I bump this card until you answer" in ask.evidence["if_unanswered"]
                assert ask.evidence["quoted"]
                assert _pending(ticket) == []

                _past_deadline(ask)
                sweep()
                sweep()

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.PLAN_RECORDED
                assert _pending(ticket) == []
                assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url, state="declined").exists()

    def _cancelled_once_more(self, ticket: Ticket, *, phase: str = "coding") -> None:
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id=phase),
            phase=phase,
            status=Task.Status.FAILED,
            failure_reason=f"{CANCELLED_PREFIX}until 2026-10-06",
            failure_kind=FailureKind.CANCELLED,
        )
        TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=1,
            error=task.failure_reason,
            result={"cancel_source": "owner"},
        )

    def test_a_second_cancelled_task_of_the_same_phase_raises_no_second_card_while_the_first_is_open(self) -> None:
        ticket = self._cancelled(986)
        sweep()
        [first] = DeferredQuestion.pending().filter(dedupe_marker__startswith=f"factory-ask:{ticket.pk}:cancel:")

        self._cancelled_once_more(ticket)
        sweep()

        assert ticket.newest_task_was_cancelled()
        assert list(
            DeferredQuestion.pending().filter(dedupe_marker__startswith=f"factory-ask:{ticket.pk}:cancel:")
        ) == [first]
        assert first.evidence["repeat_key"] == asks.repeat_key(ticket, asks.AskKind.CANCEL)

    def test_a_dismissed_cancel_card_is_carried_on_by_the_factory_without_a_second_card(self) -> None:
        ticket = self._cancelled(985)
        sweep()
        [ask] = _owner_questions()
        DeferredQuestion.consume(ask.pk, dismissed_reason="the owner dismissed it")

        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert [task.phase for task in _pending(ticket)] == ["coding"]
        assert len(_owner_questions()) == 1

    def test_an_explicit_resume_answer_still_resumes(self) -> None:
        ticket = self._cancelled(981)
        sweep()
        [ask] = _owner_questions()
        ask.apply_answer("resume", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["coding"]


class TestStartedTicketsHoldTheIntakeBudget(TestCase):
    def test_a_busy_started_ticket_without_a_marker_fills_a_slot(self) -> None:
        ticket = _started(5)
        ticket.schedule_planning()

        assert _exhausted(_scanner(limit=1)) is True
        assert _exhausted(_scanner(limit=2)) is False

    def test_an_old_claim_of_a_ticket_with_nothing_queued_holds_no_slot_is_not_released_and_goes_first(self) -> None:
        holder = _started(6)
        marker = ImplementedIssueMarker.objects.create(issue_url=holder.issue_url, overlay=_OVERLAY)
        ImplementedIssueMarker.objects.filter(pk=marker.pk).update(dispatched_at=_ago(72))

        assert release_deadlocked_holder(read_intake_budget(_OVERLAY, 1)) is None
        assert read_intake_budget(_OVERLAY, 1).holders == ()
        assert intake.assess(_OVERLAY, 1).moves_on_first == (holder.issue_url,)

    def test_a_ticket_waiting_on_its_open_pr_fills_no_slot_and_is_never_redispatched(self) -> None:
        ticket = _started(7, state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=ticket, url=f"{ticket.issue_url}/mr", repo="r", iid="1")

        outcomes = sweep()

        assert [(o.kind, o.action) for o in outcomes] == [("waiting", "none: waiting")]
        assert _exhausted(_scanner(limit=1)) is False

    def test_a_merged_ticket_is_neither_swept_nor_counted(self) -> None:
        _started(8, state=Ticket.State.MERGED)

        assert [o.kind for o in sweep()] == ["post_merge"]
        assert _exhausted(_scanner(limit=1)) is False


class TestTheSweepOpensAWriteWindowOnlyForATicketItActsOn(TestCase):
    def _unactionable_tickets(self) -> list[Ticket]:
        busy = _started(41)
        busy.schedule_planning()
        waiting = _started(42, state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=waiting, url=f"{waiting.issue_url}/mr", repo="r", iid="1")
        return [busy, waiting, _started(43, idle_hours=1)]

    def test_tickets_it_never_acts_on_open_no_write_window(self) -> None:
        self._unactionable_tickets()

        with CaptureQueriesContext(connection) as queries:
            outcomes = sweep()

        assert sorted(o.kind for o in outcomes) == ["busy", "idle", "waiting"]
        assert [q["sql"] for q in queries if _TRANSACTION_OR_WRITE_SQL.match(q["sql"])] == []

    def test_the_ticket_it_acts_on_still_gets_its_task_beside_them(self) -> None:
        others = self._unactionable_tickets()
        idle = _started(44, idle_hours=50)

        outcomes = {o.ticket: o.action for o in sweep()}

        assert [task.phase for task in _pending(idle)] == ["planning"]
        assert outcomes[idle.pk].startswith("scheduled planning")
        assert [len(_pending(ticket)) for ticket in others] == [1, 0, 0]
        assert all(outcomes[ticket.pk].startswith("none") for ticket in others)


def _another_session_rewrites_the_reservation_and_the_ticket(ticket: Ticket) -> None:
    settings = connection.settings_dict
    other = psycopg2.connect(
        dbname=settings["NAME"],
        user=settings["USER"],
        password=settings["PASSWORD"],
        host=settings["HOST"],
        port=settings["PORT"],
        options="-c lock_timeout=200",
    )
    with closing(other), other, other.cursor() as cursor:
        cursor.execute(
            "UPDATE teatree_loop_lease SET generation = generation + 1 WHERE name = %s",
            [f"started-ticket-dispatch:{ticket.pk}"],
        )
        assert cursor.rowcount == 1
        cursor.execute("UPDATE teatree_ticket SET state = state WHERE id = %s", [ticket.pk])
        assert cursor.rowcount == 1


@pytest.mark.django_db(transaction=True)
class TestDispatchHoldsNoRowLockWhileItRuns:
    @pytest.fixture(autouse=True)
    def admit_claims(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.managers_task_claim.claim_admission_block_reason", lambda: "")

    def test_dispatch_runs_without_an_atomic_block(self) -> None:
        ticket = _started(421)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        atomic_blocks: list[bool] = []

        def dispatch(_verdict: Verdict) -> str:
            atomic_blocks.append(connection.in_atomic_block)
            _another_session_rewrites_the_reservation_and_the_ticket(ticket)
            return "scheduled planning"

        with patch.object(sweep_module, "_dispatch", side_effect=dispatch):
            action = sweep_module._act(verdict)

        assert action == "scheduled planning"
        assert atomic_blocks == [False]

    def test_a_competing_tick_cannot_dispatch_the_reserved_ticket(self) -> None:
        ticket = _started(422)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        calls: list[int] = []
        competing: list[str] = []

        def dispatch(candidate: Verdict) -> str:
            calls.append(candidate.ticket.pk)
            if len(calls) == 1:
                competing.append(sweep_module._act(verdict))
            return "scheduled planning"

        with patch.object(sweep_module, "_dispatch", side_effect=dispatch):
            action = sweep_module._act(verdict)

        assert action == "scheduled planning"
        assert calls == [ticket.pk]
        assert competing[0].startswith("none")

    def test_a_ticket_with_a_new_active_task_is_rechecked_before_dispatch(self) -> None:
        ticket = _started(423)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        ticket.schedule_planning()

        claim = dispatch_module._claim
        checked_in_transaction: list[bool] = []

        def recheck(candidate: Verdict, name: str, owner: str) -> str:
            checked_in_transaction.append(connection.in_atomic_block)
            return claim(candidate, name, owner)

        with (
            patch.object(sweep_module, "_dispatch") as dispatch,
            patch.object(dispatch_module, "_claim", side_effect=recheck),
        ):
            action = sweep_module._act(verdict)

        dispatch.assert_not_called()
        assert checked_in_transaction == [True]
        assert action.startswith("none")
        assert len(_pending(ticket)) == 1

    def test_a_changed_ticket_state_is_not_dispatched_from_the_old_verdict(self) -> None:
        ticket = _started(424)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.IGNORED)

        with patch.object(sweep_module, "_dispatch") as dispatch:
            action = sweep_module._act(verdict)

        dispatch.assert_not_called()
        assert action.startswith("none")

    def test_a_failed_dispatch_releases_its_reservation_for_retry(self) -> None:
        ticket = _started(425)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None

        held: list[str] = []

        def fail_while_reserved(_verdict: Verdict) -> str:
            lease = LoopLease.objects.get(name=f"started-ticket-dispatch:{ticket.pk}")
            assert lease.owner
            assert lease.lease_expires_at > timezone.now()
            held.append(lease.owner)
            msg = "dispatch failed"
            raise RuntimeError(msg)

        with patch.object(sweep_module, "_dispatch", side_effect=fail_while_reserved):
            action = sweep_module._act(verdict)

        assert action == "error: RuntimeError: dispatch failed"
        assert len(held) == 1
        assert not LoopLease.objects.exclude(owner="").exists()
        assert sweep_module._act(verdict).startswith("scheduled planning")
        assert [task.phase for task in _pending(ticket)] == ["planning"]

    def test_an_expired_reservation_can_be_reclaimed_after_five_minutes(self) -> None:
        ticket = _started(426)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        now = timezone.now()

        with dispatch_module._reservation(verdict) as refusal:
            assert not refusal
            with patch("django.utils.timezone.now", return_value=now + dt.timedelta(seconds=301)):
                action = sweep_module._act(verdict)

        assert action.startswith("scheduled planning")
        assert [task.phase for task in _pending(ticket)] == ["planning"]

    @pytest.mark.parametrize("fails", [False, True])
    def test_released_reservations_can_be_reaped(self, *, fails: bool) -> None:
        ticket = _started(427)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        with patch.object(
            sweep_module,
            "_dispatch",
            wraps=sweep_module._dispatch,
            side_effect=RuntimeError("failed") if fails else None,
        ):
            sweep_module._act(verdict)

        with patch("django.utils.timezone.now", return_value=timezone.now() + dt.timedelta(hours=7)):
            LoopLease.objects.reap_expired_leases()

        assert not LoopLease.objects.filter(name=f"started-ticket-dispatch:{ticket.pk}").exists()


class TestIdleTicketsAreVisible(TestCase):
    def test_every_started_ticket_accounted_for_is_ok(self) -> None:
        ticket = _started(9)
        ticket.schedule_planning()
        Worktree.objects.create(
            ticket=ticket,
            overlay=_OVERLAY,
            repo_path="example-factory",
            branch="9-fixture",
            extra={"worktree_path": "/gone"},
        )
        lines: list[str] = []

        assert started_tickets_row().state is State.OK
        assert report.doctor_check(lines.append) is True
        assert lines == []

    def test_a_short_idle_warns(self) -> None:
        _started(12, idle_hours=1)
        lines: list[str] = []

        assert started_tickets_row().state is State.WARN
        assert report.doctor_check(lines.append) is True
        assert lines[0].startswith("WARN")

    def test_an_idle_past_the_alert_reds_the_probe_and_fails_the_doctor(self) -> None:
        _started(13, idle_hours=5)
        lines: list[str] = []

        assert started_tickets_row().state is State.RED
        assert report.doctor_check(lines.append) is False
        assert lines[0].startswith("FAIL")

    def test_the_doctor_runs_the_check_through_the_retro_row(self) -> None:
        _started(14, idle_hours=5)

        assert check_stale_retro_recorded() is False


class TestAnUnreadableTicketNeverBreaksTheProbe(TestCase):
    def test_an_unclassifiable_ticket_is_named_and_the_others_still_alarm(self) -> None:
        _started(16, idle_hours=5)
        broken = _started(17)
        lines: list[str] = []

        with _classify_failing_on(broken):
            row = started_tickets_row()
            passed = report.doctor_check(lines.append)

        assert row.state is State.RED
        assert _ISSUE.format(17) in row.detail
        assert "unclassifiable" in row.detail
        assert passed is False
        assert lines[0].startswith("FAIL")
        assert _ISSUE.format(17) in lines[0]

    def test_an_unclassifiable_ticket_alone_warns(self) -> None:
        broken = _started(18)
        lines: list[str] = []

        with _classify_failing_on(broken):
            row = started_tickets_row()
            passed = report.doctor_check(lines.append)

        assert row.state is State.WARN
        assert _ISSUE.format(18) in row.detail
        assert passed is True
        assert lines[0].startswith("WARN")
        assert "unclassifiable" in lines[0]

    def test_a_scan_that_cannot_read_the_tickets_is_unverified_not_fatal(self) -> None:
        for error in (DatabaseError("no such table"), RuntimeError("boom")):
            with self.subTest(error=type(error).__name__), patch.object(report, "started_tickets", side_effect=error):
                lines: list[str] = []

                row = started_tickets_row()
                passed = report.doctor_check(lines.append)

                assert row.state is State.WARN
                assert "could not be read" in row.detail
                assert passed is True
                assert lines[0].startswith("WARN")
                assert "UNVERIFIED" in lines[0]


class TestAnUnclassifiableTicketNeverStopsTheSweep(TestCase):
    def test_the_healthy_ticket_is_still_scheduled_and_the_broken_one_is_named(self) -> None:
        broken = _started(21, idle_hours=60)
        healthy = _started(22, idle_hours=50)

        with _classify_failing_on(broken):
            outcomes = sweep()

        by_ticket = {outcome.ticket: outcome for outcome in outcomes}
        assert [task.phase for task in _pending(healthy)] == ["planning"]
        assert _pending(broken) == []
        assert by_ticket[healthy.pk].action.startswith("scheduled planning")
        assert (by_ticket[broken.pk].kind, by_ticket[broken.pk].reason) == ("unclassifiable", "RuntimeError: boom")
        assert by_ticket[broken.pk].action.startswith("none")

    def test_the_recovery_chain_counts_only_what_it_acted_on(self) -> None:
        broken = _started(25, idle_hours=60)
        _started(26, idle_hours=50)

        with _classify_failing_on(broken):
            assert sweep_module.run() == 1

    def test_a_ci_hold_whose_card_is_refused_is_named_and_the_others_are_still_scheduled(self) -> None:
        broken = _started(27, state=Ticket.State.CODED, idle_hours=60)
        broken.short_description = "Retry 3x on a timeout"
        broken.extra = {
            PR_OPEN_HOLD_KEY: {"branches": {"ci-change": {"digest": "d" * 64, "files": [".gitlab-ci.yml"]}}}
        }
        broken.save()
        healthy = _started(28, idle_hours=50)

        outcomes = sweep()

        by_ticket = {outcome.ticket: outcome for outcome in outcomes}
        assert by_ticket[healthy.pk].action.startswith("scheduled planning")
        assert by_ticket[broken.pk].kind == "unclassifiable"
        assert "DeferredQuestionError" in by_ticket[broken.pk].reason

    def test_a_reset_after_the_remote_answered_that_raises_is_named_and_the_others_are_still_scheduled(self) -> None:
        broken = _started(29, idle_hours=60)
        healthy = _started(30, idle_hours=50)

        with _remote_answering_for(broken), _reset_failing_once_the_remote_answered(broken):
            outcomes = sweep()

        by_ticket = {outcome.ticket: outcome for outcome in outcomes}
        assert by_ticket[healthy.pk].action.startswith("scheduled planning")
        assert (by_ticket[broken.pk].kind, by_ticket[broken.pk].reason) == (
            "unclassifiable",
            "RuntimeError: reset failed",
        )
        assert _pending(broken) == []


class TestAnUnclassifiableTicketGetsBoundedRecovery(TestCase):
    def test_a_lone_ticket_holds_intake_until_recovery_parks_its_failed_read(self) -> None:
        broken = _started(31)
        with _classify_failing_on(broken):
            assert _exhausted(_scanner(limit=1))
            sweep()
            assert _exhausted(_scanner(limit=1))
            sweep()
            assert not _exhausted(_scanner(limit=1))
            broken.refresh_from_db()
            wait = broken.active_wait()
            assert wait and "boom" in wait["reason"]
        after = dt.datetime.fromisoformat(wait["until"]) + dt.timedelta(seconds=1)
        with patch.object(timezone, "now", return_value=after):
            sweep()
        assert [task.phase for task in _pending(broken)] == ["planning"]

    def test_its_claim_marker_still_fills_a_slot(self) -> None:
        broken = _started(36)
        ImplementedIssueMarker.objects.create(issue_url=broken.issue_url, overlay=_OVERLAY)

        with _classify_failing_on(broken):
            assert _exhausted(_scanner(limit=1)) is True
            assert [slot.issue_url for slot in read_intake_budget(_OVERLAY, 1).holders] == [broken.issue_url]

    def test_the_healthy_tickets_beside_it_still_hold_the_intake(self) -> None:
        broken = _started(32)
        busy = _started(33)
        busy.schedule_planning()

        with _classify_failing_on(broken):
            assert _exhausted(_scanner(limit=1)) is True
            assert _exhausted(_scanner(limit=2)) is True

    def test_an_idle_ticket_beside_it_holds_the_intake_alone(self) -> None:
        broken = _started(34)
        idle = _started(35)

        with _classify_failing_on(broken):
            assessment = intake.assess(_OVERLAY, 5)

        assert assessment.moves_on_first == (broken.issue_url, idle.issue_url)
        assert assessment.holders == ()
        assert (assessment.unexplained, assessment.unmoved) == (2, 2)


class TestTheReportWritesNothing(TestCase):
    def test_report_names_the_planned_action_per_ticket(self) -> None:
        ticket = _started(15)
        out = StringIO()

        call_command("started_tickets", "report", "--json", stdout=out)

        [row] = json.loads(out.getvalue())
        assert (row["ticket"], row["kind"], row["action"]) == (ticket.pk, "idle", "would schedule planning")
        assert _pending(ticket) == []


class TestAHeadlessReviewIsNeverReMintedByTheSweep(TestCase):
    def test_a_review_its_claim_can_re_arm_is_waited_for(self) -> None:
        ticket = _headless_failed_review(116, claim_attempts=1)
        _authors_pr(116)
        claim = AutoReviewDispatch.objects.get(pr_id=116)
        AutoReviewDispatch.objects.filter(pk=claim.pk).update(slug=_BILLINGAPI_SLUG.upper())

        with _forge_says("open") as forge_read:
            outcome = _outcome_of(ticket)

        forge_read.assert_not_called()
        assert len(_reviews(ticket)) == 1
        assert outcome.kind == "waiting"
        assert f"review claim {claim.pk} " in outcome.reason
        assert outcome.action == "none: waiting"

    def test_a_waiting_ticket_opens_no_write_window(self) -> None:
        _authors_pr(116)
        _headless_failed_review(116, claim_attempts=1)

        with _forge_says("open"), CaptureQueriesContext(connection) as queries:
            sweep()

        assert [q["sql"] for q in queries if _TRANSACTION_OR_WRITE_SQL.match(q["sql"])] == []

    def test_a_claim_that_cannot_be_re_armed_leaves_the_ticket_idle_and_mints_nothing(self) -> None:
        spent = (
            (MAX_DISPATCH_ATTEMPTS, AutoReviewDispatch.State.DISPATCHED),
            (1, AutoReviewDispatch.State.RESOLVED),
            (1, AutoReviewDispatch.State.REFUSED),
            (1, AutoReviewDispatch.State.SUPERSEDED),
        )
        for number, (attempts, state) in enumerate(spent, start=130):
            with self.subTest(attempts=attempts, state=state):
                ticket = _headless_failed_review(number, claim_attempts=attempts)
                AutoReviewDispatch.objects.filter(pr_id=number).update(state=state)
                _authors_pr(number)

                with _forge_says("open"):
                    outcome = _outcome_of(ticket)

                assert len(_reviews(ticket)) == 1
                assert outcome.kind == "idle"
                assert "no review minted" in outcome.action

    def test_the_newest_claim_decides_whether_the_ticket_waits(self) -> None:
        ticket = _headless_failed_review(118, claim_attempts=1)
        [failed] = _reviews(ticket)
        _claim(failed, 118, attempts=MAX_DISPATCH_ATTEMPTS, head="b" * 40)
        _authors_pr(118)

        with _forge_says("open"):
            outcome = _outcome_of(ticket)

        assert len(_reviews(ticket)) == 1
        assert outcome.kind == "idle"

    def test_a_headless_review_that_just_failed_waits_out_the_idle_grace(self) -> None:
        ticket = _headless_failed_review(150, claim_attempts=None, hours_ago=0.5)

        with _forge_says("open"):
            outcome = _outcome_of(ticket)

        assert (outcome.kind, outcome.action) == ("idle", "none: idle")

    def test_a_ticket_without_a_claim_mints_nothing(self) -> None:
        ticket = _headless_failed_review(119, claim_attempts=None)
        _authors_pr(119)

        with _forge_says("open"):
            outcome = _outcome_of(ticket)

        assert len(_reviews(ticket)) == 1
        assert outcome.kind == "idle"
        assert "no review minted" in outcome.action

    def test_a_resume_answer_mints_no_review_and_does_not_say_one_is_not_owed(self) -> None:
        ticket = _headless_failed_review(122, claim_attempts=None)
        question = DeferredQuestion.record("the review halted, resume?", dedupe_marker="headless-resume")

        with _forge_says("open"):
            text = ladder.apply_answer(ticket, "resume", phase="reviewing", source=question)

        assert len(_reviews(ticket)) == 1
        assert "no review is owed" not in text
        assert "no review minted" in text

    def test_a_ticket_with_a_recorded_head_is_still_re_reviewed_with_a_recordable_task(self) -> None:
        ticket = _reviewer(123, reviewed_sha=_HEAD)
        _claim(_failed(ticket, "reviewing", hours_ago=48), 123, attempts=1)
        _authors_pr(123)

        with _forge_says("open"):
            sweep()

        [fresh] = _pending(ticket)
        assert fresh.phase == "reviewing"
        assert unrecordable_review_refusal(fresh, phase="reviewing") is None

    def test_an_author_ticket_whose_issue_url_names_a_pr_is_retried_at_once(self) -> None:
        ticket = _started(140, state=Ticket.State.TESTED)
        Ticket.objects.filter(pk=ticket.pk).update(issue_url=_BILLINGAPI_MR.format(140))
        _failed(ticket, "reviewing", hours_ago=0.5)

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["reviewing"]

    def test_a_settled_pr_retires_a_ticket_without_a_claim(self) -> None:
        ticket = _headless_failed_review(124, claim_attempts=None)

        with _forge_says("merged"):
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert len(_reviews(ticket)) == 1

    def test_a_settled_pr_row_stops_the_wait_and_the_ticket_is_retired(self) -> None:
        ticket = _headless_failed_review(125, claim_attempts=1)
        _authors_pr(125)
        PullRequest.objects.record_forge_merge(slug=_BILLINGAPI_SLUG, pr_id=125)

        with _forge_says("merged"):
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert len(_reviews(ticket)) == 1


@pytest.mark.parametrize(
    ("reply", "answer"),
    [
        ("Ignore: cancelled on purpose.", asks.Answer.IGNORE),
        ("INVESTIGATE - and the investigation is", asks.Answer.INVESTIGATE),
        ("ignore - stale", asks.Answer.IGNORE),
        ("resume", asks.Answer.RESUME),
        ("try a smaller diff", None),
    ],
)
def test_an_answer_is_read_from_its_leading_word(reply: str, answer: asks.Answer | None) -> None:
    assert asks.read_answer(reply) is answer


def test_the_state_phase_map_matches_core() -> None:
    assert phases.STATE_PHASE == AUTHOR_STATE_PHASE


class TestTheSweepReadsTheAdmissionBeforeItsWindow(TestCase):
    def test_the_facts_are_read_when_the_context_opens_and_reused_inside_it(self) -> None:
        ticket = _reviewer(380, reviewed_sha=_HEAD)
        reads: list[int] = []

        def read(subject: Ticket) -> AdmissionFacts:
            reads.append(subject.pk)
            return AdmissionFacts()

        with _forge_says("open"), patch("teatree.core.models.ticket_review_admission.get_resolver", return_value=read):
            with review_states([ticket]):
                assert reads == [ticket.pk]
                assert read_admission_facts(ticket) == AdmissionFacts()
                assert reads == [ticket.pk]
            assert read_admission_facts(ticket) == AdmissionFacts()
            assert reads == [ticket.pk, ticket.pk]
