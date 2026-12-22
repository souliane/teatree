"""Operational halts repair themselves without spending the owner's attention."""

import datetime as dt
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.escalation import ESCALATION_DEADLINE, record_request, settle_request
from teatree.core.answering.standing_order import PARKED_MARKER_PREFIX
from teatree.core.backend_protocols import IssueOpenState
from teatree.core.factory.parked_ticket_decision import TRY_AGAIN_ANSWER, listed_tasks
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, Parked, blocked, set_aside_cards
from teatree.core.models.blocked_work import blocked_work
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_actions import RELEASED_MARKER_PREFIX
from teatree.core.models.task_handoff import record_deferred_question
from teatree.core.models.ticket_review_admission import AdmissionFacts
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions, reask_escalated_questions
from teatree.loop.question_drain import drain_pending_questions
from teatree.loop.scanners.parked_ticket_question import ParkedTicketQuestionScanner
from teatree.started_tickets import asks, drain, ladder, parks, phases, recovery
from teatree.started_tickets.push_job import RETRY_COOLDOWN, Push, PushJob
from teatree.started_tickets.stranded import Checkout, Unpushed
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Kind, Verdict
from tests._stranded_fixtures import BRANCH, Slot, git, record_checkout, stranded
from tests.teatree_core.test_owner_question_ping_wait import _backend
from tests.teatree_started_tickets.test_started_tickets import (
    _authors_pr,
    _failed,
    _forge_says,
    _outcome_of,
    _owner_questions,
    _pending,
    _reviewer,
    _started,
)

RECOVERY_KEY = "factory_operational_recovery"
CAUSES = (
    ("push", "push refused: the push gate refused this branch"),
    ("remote", "the remote could not be read: could not resolve host"),
    ("gate", "gate refusal: the command was denied by the gate"),
    ("capability", "capability_missing: reviewer cannot run here"),
    ("access", "missing access: authentication failed"),
    ("provisioning", "provisioning failed: database did not start"),
    ("test_environment", "test environment failure: database connection refused"),
    ("checkout", "checkout failed: branch not found"),
)

#: The sample failure classifies as an outage: the run never judged the work, so it earns its one re-run.
_SAYS_NOTHING_ABOUT_THE_WORK = frozenset({"test_environment"})


def _fail_pending(ticket: Ticket, error: str) -> Task:
    [task] = _pending(ticket)
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=error)
    return task


def _card(decision: AdminDecision = AdminDecision.PUBLIC_POST) -> QuestionCard:
    return QuestionCard(
        about=CardSubject.factory("The widget rollout plan"),
        decision=decision,
        checked=("The documented choices do not settle this question.",),
        blocker="Only the owner knows which outcome the product needs.",
        why="The answer changes the product design.",
    )


ACCESS_QUESTION = (
    "Can you check that a valid GitLab access token actually reaches this run, "
    "since the browser test still cannot sign in?"
)


def _needs_input(task: Task, decision: AdminDecision = AdminDecision.CREDENTIALS) -> DeferredQuestion:
    task.attempts.update(
        result={
            "needs_user_input": True,
            "user_input_reason": ACCESS_QUESTION,
            "user_input_kind": decision.value,
            "user_input_checked": ["The browser test still cannot sign in."],
            "user_input_card": {
                "blocker": "The browser test cannot sign in.",
                "why": "The run needs access to continue.",
            },
        }
    )
    return record_deferred_question(task)


class TestNeedsInputAccessRecovery(TestCase):
    def test_credentials_stop_is_withheld_answered_and_resumed_by_the_factory(self) -> None:
        ticket = _started(1810, state=Ticket.State.CODED)
        task = _failed(ticket, "testing")
        row = _needs_input(task)
        backend = _backend()
        assert row.is_pending
        assert row.dedupe_marker.startswith(f"needs-input:{ticket.pk}:")
        assert row.evidence["decision"] == "credentials"
        assert row.parked_task == task

        assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend) == (0, 0)
        backend.post_message.assert_not_called()
        with self.assertLogs("teatree.started_tickets.recovery", level="INFO") as logs:
            sweep()

        row.refresh_from_db()
        assert row.answer_text.startswith("The factory serves forge reads without a person.")
        assert 't3 teatree forge_read <api-path> --why "<text>"' in row.answer_text
        assert "capability_missing" in row.answer_text
        assert "remedy" in row.answer_text
        assert "never ask a person" in row.answer_text
        assert "every test login the stores hold" in row.answer_text
        assert "agent_mailbox_send" in row.answer_text
        assert "continue with what you have" not in row.answer_text
        assert row.answered_at is not None
        assert row.applied_at is not None
        assert row.resolved_via == DeferredQuestion.ResolvedVia.POLICY
        assert row.audits.filter(action="answered", resolver_id="factory", answer_text=row.answer_text).count() == 1
        [resume] = task.child_tasks.all()
        assert resume.status == Task.Status.PENDING
        assert row.answer_text in resume.execution_reason
        assert not DeferredQuestion.owner_pending().exists()
        ticket.refresh_from_db()
        assert ticket.extra[RECOVERY_KEY]["access"]["retries"] == 1
        assert ticket.extra[RECOVERY_KEY]["access"]["failure"] == ACCESS_QUESTION
        assert len(logs.records) == 1
        message = logs.records[0].getMessage()
        for field in ("who=factory", f"ticket={ticket.pk}", f"question={row.pk}", "cause=access", "when="):
            assert field in message

    def test_an_access_stop_after_the_factory_answered_once_goes_to_the_admin_instead_of_a_park(self) -> None:
        ticket = _started(1811, state=Ticket.State.CODED)
        task = _failed(ticket, "testing")
        _needs_input(task)
        sweep()
        # a run that stops to ask completes its task without an error, as the attempt recorder stamps it
        [task] = task.child_tasks.all()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
        again = _needs_input(task)
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend)
        sweep()
        assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend) == (1, 1)

        again.refresh_from_db()
        ticket.refresh_from_db()
        assert again.is_pending
        assert again.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert again.slack_ts
        assert not task.child_tasks.exists()
        assert "parked" not in ticket.extra[RECOVERY_KEY]["access"]
        assert "Operational recovery exhausted" not in ticket.context

    def test_a_stop_asking_a_person_to_act_on_the_forge_reaches_the_admin_unanswered(self) -> None:
        ticket = _started(1817, state=Ticket.State.CODED)
        task = _failed(ticket, "testing")
        row = _needs_input(task)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            question="Will you close the colleague's issue about stale decision loading in GitLab yourself?"
        )
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend)
        sweep()
        assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend) == (1, 1)

        row.refresh_from_db()
        assert row.is_pending
        assert row.answer_text == ""
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert row.slack_ts
        assert not task.child_tasks.exists()
        assert not recovery.AccessQuestion.needs_input_access(row)

    def test_an_access_question_no_task_waits_on_resolves_nothing(self) -> None:
        row = DeferredQuestion.objects.create(question="May the run read the registry?", dedupe_marker="needs-input:0")

        assert recovery.AccessQuestion.resolve_access(row) == "none: access question already settled"
        assert not Task.objects.exists()

    def test_a_credentials_stop_of_another_overlay_is_left_to_the_owner(self) -> None:
        ticket = _started(1816, state=Ticket.State.CODED)
        Ticket.objects.filter(pk=ticket.pk).update(overlay="t3-another")
        task = _failed(ticket, "testing")
        row = _needs_input(task)

        assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=_backend()) == (1, 1)
        sweep()

        row.refresh_from_db()
        assert row.is_pending
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert not task.child_tasks.exists()

    def test_design_and_product_stops_still_reach_the_owner_unchanged(self) -> None:
        for number, decision in enumerate((AdminDecision.ARCHITECTURE, AdminDecision.PRODUCT_SCOPE), start=1812):
            with self.subTest(decision=decision):
                ticket = _started(number, state=Ticket.State.CODED)
                task = _failed(ticket, "testing")
                row = _needs_input(task, decision)
                evidence = row.evidence.copy()

                assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=_backend()) == (1, 1)
                sweep()

                row.refresh_from_db()
                assert row.is_pending
                assert row.slack_ts
                assert row.question == ACCESS_QUESTION
                assert row.evidence == evidence
                assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
                assert not task.child_tasks.exists()


class TestOperationalHaltsRecover(TestCase):
    def test_completion_without_a_successful_attempt_keeps_the_recovery_budget(self) -> None:
        ticket = _started(1807, state=Ticket.State.CODED)
        _failed(ticket, "testing", error="provision_failed: the database did not start")
        now = timezone.now()
        with patch("django.utils.timezone.now", side_effect=lambda: now):
            _outcome_of(ticket)
            now += dt.timedelta(minutes=31)
            _outcome_of(ticket)
            [task] = _pending(ticket)
            Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
            _failed(ticket, "testing", error="provision_failed: the database did not start")
            now += dt.timedelta(minutes=31)

            outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.extra[RECOVERY_KEY]["provisioning"]["retries"] == 1
        assert outcome.action.startswith("parked"), outcome.action

    def test_missing_core_credentials_enter_access_recovery(self) -> None:
        for number, source in enumerate(("credential_missing", ""), start=1800):
            with self.subTest(source=source):
                ticket = _started(number, state=Ticket.State.CODED)
                task = _failed(ticket, "testing", error="no ANTHROPIC_API_KEY credential available")
                task.attempts.update(failure_kind=source)

                _outcome_of(ticket)

                ticket.refresh_from_db()
                assert ticket.extra[RECOVERY_KEY]["access"]["retries"] == 0
                assert _owner_questions() == []

    def test_reviewer_recovery_parks_without_debugging(self) -> None:
        ticket = _reviewer(1802, reviewed_sha="a" * 40)
        _authors_pr(1802)
        _failed(ticket, "reviewing", error="Missing access to the repository")
        now = timezone.now()
        with patch("django.utils.timezone.now", side_effect=lambda: now), _forge_says("open"):
            _outcome_of(ticket)
            now += dt.timedelta(minutes=31)
            outcome = _outcome_of(ticket)
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "parked" in outcome.action
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert ticket.extra[RECOVERY_KEY]["access"]["debugging"] == 0
        assert ticket.extra["labels"] == ["factory::parked"]
        assert ticket.context.count("Operational recovery exhausted") == 1
        assert "access" in ticket.context
        assert _owner_questions() == []

    def test_a_phase_that_had_its_re_run_parks_without_debugging(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED, overlay="t3-teatree")
        ticket.merge_extra(
            set_keys={RECOVERY_KEY: {"gate": {"retries": 3, "debugging": 0, "after": timezone.now().isoformat()}}}
        )
        _failed(ticket, "testing", error="gate refused")

        outcome = _outcome_of(ticket)
        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "parked" in outcome.action
        assert _pending(ticket) == []
        assert ticket.extra[RECOVERY_KEY]["gate"]["debugging"] == 0
        assert ticket.extra["labels"] == ["factory::parked"]
        assert ticket.context.count("Operational recovery exhausted") == 1

    def test_a_pending_operational_ask_is_settled_and_the_phase_parks_without_debugging(self) -> None:
        ticket = _started(1803, state=Ticket.State.CODED)
        row = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=0, problem="push refused")
        now = timezone.now()
        with patch("django.utils.timezone.now", side_effect=lambda: now):
            _outcome_of(ticket)
            now += dt.timedelta(minutes=31)
            outcome = _outcome_of(ticket)

        row.refresh_from_db()
        ticket.refresh_from_db()
        assert outcome.action.startswith("parked"), outcome.action
        assert not row.is_pending
        assert _pending(ticket) == []
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert ticket.extra[RECOVERY_KEY]["push"]["parked"] is True

    def test_each_cause_parks_once_after_the_cooldown_and_at_most_one_re_run(self) -> None:
        for number, (cause, error) in enumerate(CAUSES, start=1500):
            with self.subTest(cause=cause):
                ticket = _started(number, state=Ticket.State.CODED)
                _failed(ticket, "testing", error=error)
                _failed(ticket, "testing", error=error)
                clock = {"now": timezone.now()}
                with patch("django.utils.timezone.now", side_effect=lambda clock=clock: clock["now"]):
                    _outcome_of(ticket)
                    # Ticks inside the cooldown act on nothing.
                    _outcome_of(ticket)
                    assert _pending(ticket) == []
                    assert _owner_questions() == []
                    clock["now"] += dt.timedelta(minutes=31)
                    parked = _outcome_of(ticket)
                    if cause in _SAYS_NOTHING_ABOUT_THE_WORK:
                        assert parked.action.startswith("retrying testing"), parked.action
                        _fail_pending(ticket, error)
                        clock["now"] += dt.timedelta(minutes=31)
                        parked = _outcome_of(ticket)
                    for _ in range(3):
                        assert _outcome_of(ticket).kind == "waiting"
                    ticket.refresh_from_db()
                    assert "parked" in parked.action, parked.action
                    assert ticket.extra["labels"].count("factory::parked") == 1
                    assert ticket.context.count("Operational recovery exhausted") == 1
                    assert cause in ticket.context
                    assert not ticket.tasks.filter(phase="debugging").exists()
                    [row] = DeferredQuestion.objects.filter(dedupe_marker=f"factory-recovery:{ticket.pk}:{cause}")
                    assert row.audience == DeferredQuestion.Audience.INTERNAL
                    assert row.evidence["operational_cause"] == cause
                    assert _pending(ticket) == []
                    assert _owner_questions() == []
                    assert reask_escalated_questions(backend=MagicMock()) == (0, 0)

    def test_counts_survive_new_attempts_and_are_separate_for_each_cause_and_ticket(self) -> None:
        first = _started(1600, state=Ticket.State.CODED)
        second = _started(1601, state=Ticket.State.CODED)
        now = timezone.now()
        with patch("django.utils.timezone.now", side_effect=lambda: now):
            for ticket in (first, second):
                for _ in range(2):
                    _failed(ticket, "testing", error="gate refusal: denied")
            for ticket in (first, second):
                _outcome_of(ticket)
            now += dt.timedelta(minutes=31)
            ladder.on_halt(Verdict(first, Kind.HALTED, "gate refusal: denied", phase="testing"))
            _failed(first, "testing", error="capability_missing: cannot run")
            ladder.on_halt(Verdict(first, Kind.HALTED, "capability_missing: cannot run", phase="testing"))
            now += dt.timedelta(minutes=31)
            ladder.on_halt(Verdict(first, Kind.HALTED, "capability_missing: cannot run", phase="testing"))
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.extra[RECOVERY_KEY]["gate"].get("parked") is True
        assert first.extra[RECOVERY_KEY]["capability"].get("parked") is True
        assert second.extra[RECOVERY_KEY]["gate"].get("parked") is None
        assert second.extra[RECOVERY_KEY]["gate"]["retries"] == 0

    def test_a_genuinely_unknown_halt_still_gets_an_owner_card(self) -> None:
        ticket = _started(1602)
        verdict = Verdict(ticket, Kind.HALTED, "The requirements contradict each other.", phase="planning")
        ladder.ask(verdict, asks.AskKind.HALT, problem=verdict.reason)

        [row] = _owner_questions()
        assert row.evidence["decision"] == "architecture"

    def test_a_recorded_capability_source_is_operational_even_without_a_recognisable_message(self) -> None:
        ticket = _started(1603, state=Ticket.State.CODED)
        task = _failed(ticket, "testing", error="No eligible executor.")
        task.attempts.update(failure_kind="capability_missing")

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.extra[RECOVERY_KEY]["capability"]["retries"] == 0
        assert _owner_questions() == []

    def test_a_ticket_parked_on_an_admin_card_is_not_run_again(self) -> None:
        ticket = _started(1604, state=Ticket.State.CODED)
        task = _failed(ticket, "coding", error="capability_missing: the hook repository could not be fetched")
        card = blocked(
            BlockedStep(
                cause=BlockedCause.MISSING_CAPABILITY,
                subject="the hook repository absent-hooks",
                ask="Can the factory bot be given read access to the hook repository absent-hooks?",
                stuck="The run cannot commit: its checks need the hook repository absent-hooks.",
                checked=("The worker's fetch of absent-hooks ended with: the remote has no such repository.",),
                task=task,
            )
        )
        assert isinstance(card, Parked)

        outcome = _outcome_of(ticket)

        assert not Task.objects.filter(ticket=ticket, pk__gt=task.pk).exists(), outcome
        assert DeferredQuestion.owner_pending().get() == card.question

    def test_worked_on_code_refused_for_a_missing_plan_is_never_sent_back_to_planning(self) -> None:
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.CODED,
            overlay="t3-teatree",
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/22",
        )

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert not ticket.tasks.filter(status=Task.Status.PENDING, phase="planning").exists()
        assert RECOVERY_KEY not in (ticket.extra or {})

    def test_a_missing_plan_during_a_re_run_of_worked_on_code_parks_instead_of_re_planning(self) -> None:
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.CODED,
            overlay="t3-teatree",
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/23",
        )
        past = (timezone.now() - dt.timedelta(hours=1)).isoformat()
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"provisioning": {"retries": 0, "debugging": 0, "after": past}}})
        _failed(ticket, "testing", error="provision_failed: the database did not start")

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("parked"), outcome.action
        assert ticket.state == Ticket.State.CODED
        assert not ticket.tasks.filter(status=Task.Status.PENDING, phase="planning").exists()
        assert ticket.extra[RECOVERY_KEY]["provisioning"]["retries"] == 0
        assert _owner_questions() == []

    def test_parking_reuses_the_tickets_existing_hold_label(self) -> None:
        ticket = _started(1604, state=Ticket.State.CODED)
        ticket.merge_extra(
            set_keys={
                "labels": ["status::on-hold"],
                RECOVERY_KEY: {"gate": {"retries": 3, "debugging": 3, "after": timezone.now().isoformat()}},
            }
        )
        _failed(ticket, "testing", error="gate refusal: unavailable")

        _outcome_of(ticket)
        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.extra["labels"] == ["status::on-hold"]
        assert ticket.context.count("Operational recovery exhausted") == 1


class TestDrainFailuresRecover(TestCase):
    @pytest.fixture
    def _slot(self, tmp_path: Path) -> None:
        self.slot = Slot.build(tmp_path)

    @pytest.mark.usefixtures("_slot")
    def test_refused_and_crashed_pushes_retry_with_the_existing_cooldown(self) -> None:
        for number, pushes in enumerate(
            (
                (),
                (
                    Push(
                        path=str(self.slot.path),
                        branch=BRANCH,
                        sha=self.slot.local_head,
                        landed=False,
                        pushed_sha="",
                        detail="gate refused",
                        notes="",
                    ),
                ),
            ),
            start=1650,
        ):
            with self.subTest(pushes=pushes):
                ticket = stranded(self.slot, number, Ticket.State.CODED)
                clock = {"now": timezone.now()}
                job = PushJob(str(number), ticket.pk, "FAILED", clock["now"], clock["now"], pushes, "push failed")
                verdict = Verdict(ticket, Kind.STRANDED, "push failed", push=job)
                with (
                    patch("django.utils.timezone.now", side_effect=lambda clock=clock: clock["now"]),
                    patch("teatree.started_tickets.push_job.queue", return_value="queued") as queue,
                ):
                    drain.run(verdict)
                    queue.assert_not_called()
                    assert _owner_questions() == []
                    clock["now"] += dt.timedelta(minutes=31)
                    drain.run(verdict)
                    queue.assert_called_once()
                    ticket.refresh_from_db()
                    assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == 1

    def _unlanded(self, *, seat_wait: bool) -> Push:
        push = Push(
            path=str(self.slot.path),
            branch=BRANCH,
            sha=self.slot.local_head,
            landed=False,
            pushed_sha="",
            detail="gate-aborted: the pre-push gates did not reach a verdict",
            notes="",
        )
        return Push(**push, seat_wait=True) if seat_wait else push

    def _retried(self, number: int, *pushes: Push, spent: int = 0) -> tuple[str, Ticket]:
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        failed_at = timezone.now() - dt.timedelta(hours=2)
        if spent:
            ticket.merge_extra(set_keys={RECOVERY_KEY: {"push": {"retries": spent, "debugging": 0}}})
        job = PushJob(str(number), ticket.pk, "SUCCESSFUL", failed_at, failed_at, pushes, "")

        with patch("teatree.started_tickets.push_job.queue", return_value="queued"):
            action = drain.run(Verdict(ticket, Kind.STRANDED, "push refused", push=job))

        ticket.refresh_from_db()
        return action, ticket

    @pytest.mark.usefixtures("_slot")
    def test_a_push_whose_checks_waited_for_a_seat_is_pushed_again_and_spends_no_retry(self) -> None:
        action, ticket = self._retried(1653, self._unlanded(seat_wait=True))

        assert action.startswith("queued push retry")
        assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == 0

    @pytest.mark.usefixtures("_slot")
    def test_control_a_push_whose_checks_stopped_for_another_reason_spends_a_retry(self) -> None:
        action, ticket = self._retried(1654, self._unlanded(seat_wait=False))

        assert action.startswith("queued push retry")
        assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == 1

    @pytest.mark.usefixtures("_slot")
    def test_a_seat_wait_beside_another_pushs_refusal_does_not_spare_that_refusal_its_retry(self) -> None:
        _, ticket = self._retried(1655, self._unlanded(seat_wait=True), self._unlanded(seat_wait=False))

        assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == 1

    @pytest.mark.usefixtures("_slot")
    def test_at_the_retry_limit_a_seat_wait_is_pushed_again_and_nothing_is_investigated_or_parked(self) -> None:
        action, ticket = self._retried(1656, self._unlanded(seat_wait=True), spent=recovery.MAX_ATTEMPTS)

        assert action.startswith("queued push retry")
        push = ticket.extra[RECOVERY_KEY]["push"]
        assert (push["retries"], push["debugging"], push.get("parked", False)) == (recovery.MAX_ATTEMPTS, 0, False)
        assert not ticket.tasks.filter(phase="debugging").exists()

    @pytest.mark.usefixtures("_slot")
    def test_control_at_the_retry_limit_another_stop_is_investigated(self) -> None:
        action, ticket = self._retried(1657, self._unlanded(seat_wait=False), spent=recovery.MAX_ATTEMPTS)

        assert not action.startswith("queued push retry")
        assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == recovery.MAX_ATTEMPTS

    def _shipped_with_no_plan(self, number: int, state: str) -> Ticket:
        ticket = _started(number)
        Ticket.objects.filter(pk=ticket.pk).update(state=state)
        record_checkout(ticket, self.slot)
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"push": {"retries": recovery.MAX_ATTEMPTS, "debugging": 0}}})
        return Ticket.objects.get(pk=ticket.pk)

    def _recover_its_refused_push(
        self, ticket: Ticket, retry: Callable[[], str | None] = lambda: "queued push retry"
    ) -> str:
        failed_at = timezone.now() - dt.timedelta(hours=2)
        pushes = (self._unlanded(seat_wait=False),)
        job = PushJob(str(ticket.pk), ticket.pk, "SUCCESSFUL", failed_at, failed_at, pushes, "")
        verdict = Verdict(ticket, Kind.STRANDED, "push refused", push=job)
        action = recovery.recover(verdict, "push", "push refused", retry=retry)
        ticket.refresh_from_db()
        return action

    def _assert_parked_on_its_refused_push(self, ticket: Ticket, state: str, *, refused: str) -> None:
        action = self._recover_its_refused_push(ticket)

        assert action.startswith("parked"), action
        [card] = _park_cards(ticket, "push")
        assert card.is_pending
        assert refused in card.evidence["failure"]
        assert (ticket.state, ticket.tasks.filter(phase="planning").exists()) == (state, False)
        assert ticket.extra[RECOVERY_KEY]["push"]["parked"] is True

    @pytest.mark.usefixtures("_slot")
    def test_a_shipped_ticket_with_no_plan_whose_push_is_out_of_retries_parks_and_is_never_re_planned(self) -> None:
        for number, state in ((1664, Ticket.State.PR_OPENED), (1665, Ticket.State.REVIEW_REQUESTED)):
            with self.subTest(state=state):
                ticket = self._shipped_with_no_plan(number, state)
                self._assert_parked_on_its_refused_push(ticket, state, refused="past the planning phase")

    @pytest.mark.usefixtures("_slot")
    def test_a_shipped_ticket_with_no_plan_under_a_recorded_wait_is_left_for_the_sweep_after_the_wait(self) -> None:
        ticket = self._shipped_with_no_plan(1667, Ticket.State.REVIEW_REQUESTED)
        ticket.record_wait("the reviewer is away", until=timezone.now() + dt.timedelta(days=1), set_by="tests")

        action = self._recover_its_refused_push(ticket)

        assert action.startswith("none:"), action
        assert "the reviewer is away" in action
        assert (_park_cards(ticket, "push"), ticket.tasks.filter(phase="planning").exists()) == ([], False)
        assert not ticket.extra[RECOVERY_KEY]["push"].get("parked")

    @pytest.mark.usefixtures("_slot")
    def test_a_retry_or_re_run_a_recorded_wait_refuses_is_tried_after_it_with_nothing_parked_or_spent(self) -> None:
        error = "test environment failure: database connection refused"
        for number, cause in ((1669, "push"), (1670, "test_environment")):
            with self.subTest(cause=cause):
                ticket = _started(number, state=Ticket.State.CODED)
                record_checkout(ticket, self.slot)
                _failed(ticket, "testing", error=error)
                due = (timezone.now() - dt.timedelta(hours=1)).isoformat()
                ticket.merge_extra(set_keys={RECOVERY_KEY: {cause: {"retries": 0, "debugging": 0, "after": due}}})
                ticket.record_wait("the reviewer is away", until=timezone.now() + dt.timedelta(days=1), set_by="tests")
                ticket = Ticket.objects.get(pk=ticket.pk)

                if cause == "push":
                    action = self._recover_its_refused_push(ticket, retry=lambda t=ticket: str(phases.schedule(t, "")))
                else:
                    action = recovery.recover(Verdict(ticket, Kind.HALTED, error, phase="testing"), cause, error)

                ticket.refresh_from_db()
                assert action.startswith("none:"), action
                assert "the reviewer is away" in action
                assert (_park_cards(ticket, cause), _pending(ticket), _owner_questions()) == ([], [], [])
                assert ticket.extra[RECOVERY_KEY][cause]["retries"] == 0
                assert not ticket.extra[RECOVERY_KEY][cause].get("parked")

    @pytest.mark.usefixtures("_slot")
    def test_a_planned_ticket_under_a_recorded_wait_is_not_parked_when_its_investigation_waits_too(self) -> None:
        ticket = _started(1668, state=Ticket.State.REVIEW_REQUESTED)
        record_checkout(ticket, self.slot)
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"push": {"retries": recovery.MAX_ATTEMPTS, "debugging": 0}}})
        ticket.record_wait("the reviewer is away", until=timezone.now() + dt.timedelta(days=1), set_by="tests")

        action = self._recover_its_refused_push(ticket)

        assert action.startswith("none:"), action
        assert "the reviewer is away" in action
        assert (_park_cards(ticket, "push"), ticket.tasks.filter(phase="debugging").exists()) == ([], False)
        assert ticket.extra[RECOVERY_KEY]["push"]["debugging"] == 0
        assert not ticket.extra[RECOVERY_KEY]["push"].get("parked")

    @pytest.mark.usefixtures("_slot")
    def test_a_shipped_ticket_with_no_plan_parked_on_a_blocked_step_parks_its_refused_push_too(self) -> None:
        ticket = self._shipped_with_no_plan(1666, Ticket.State.REVIEW_REQUESTED)
        step = BlockedStep(
            cause=BlockedCause.NEEDS_DECISION,
            subject="the widget rollout scope",
            ask="Which rollout scope should the widget ship with?",
            stuck="The e2e run cannot pick a rollout scope on its own.",
            checked=("The ticket names two scopes and prefers neither.",),
            task=_failed(ticket, "e2e"),
        )
        parked = blocked(step)
        assert isinstance(parked, Parked)

        self._assert_parked_on_its_refused_push(
            ticket,
            Ticket.State.REVIEW_REQUESTED,
            refused=f"waits for an admin's answer to question {parked.question.pk}",
        )

    @pytest.mark.usefixtures("_slot")
    def test_a_push_retry_reads_the_checkout_outside_the_write_transaction_and_queues_inside_it(self) -> None:
        ticket = stranded(self.slot, 1652, Ticket.State.CODED)
        failed_at = timezone.now() - dt.timedelta(hours=2)
        refused = Push(
            path=str(self.slot.path),
            branch=BRANCH,
            sha=self.slot.local_head,
            landed=False,
            pushed_sha="",
            detail="gate refused",
            notes="",
        )
        job = PushJob("1652", ticket.pk, "SUCCESSFUL", failed_at, failed_at, (refused,), "")
        outside = len(connection.atomic_blocks)
        depths: dict[str, list[int]] = {"read": [], "queue": []}
        read = Checkout.reading

        def reading(checkout: Checkout, *, max_age: float | None = None) -> object:
            depths["read"].append(len(connection.atomic_blocks) - outside)
            return read(checkout, max_age=max_age)

        def queue(*_args: object) -> str:
            depths["queue"].append(len(connection.atomic_blocks) - outside)
            return "queued"

        with (
            patch.object(Checkout, "reading", reading),
            patch("teatree.started_tickets.push_job.queue", side_effect=queue),
        ):
            action = drain.run(Verdict(ticket, Kind.STRANDED, "push refused", push=job))

        assert action.startswith("queued push retry")
        assert (set(depths["read"]), depths["queue"]) == ({0}, [1])
        ticket.refresh_from_db()
        assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == 1

    @pytest.mark.usefixtures("_slot")
    def test_a_push_failure_that_is_cooling_down_only_reads_whether_the_forge_holds_the_branch(self) -> None:
        ticket = stranded(self.slot, 1653, Ticket.State.CODED)
        now = timezone.now()
        job = PushJob("1653", ticket.pk, "FAILED", now, now, (), "push failed")
        ahead = Unpushed(self.slot.path, BRANCH, self.slot.local_head, ("c1",))

        with (
            patch.object(Checkout, "reading", return_value=ahead) as reading,
            patch("teatree.started_tickets.push_job.queue") as queue,
        ):
            action = drain.run(Verdict(ticket, Kind.STRANDED, "push failed", push=job))

        assert "cooling down" in action
        assert (reading.call_count, queue.called) == (1, False)

    def test_a_push_that_lands_clears_the_push_remote_and_checkout_budgets(self) -> None:
        ticket = _started(1660, state=Ticket.State.REVIEW_REQUESTED)
        spent = {"retries": 3, "debugging": 1, "after": timezone.now().isoformat()}
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"push": spent, "remote": spent, "checkout": spent, "gate": spent}})
        landed = Push(
            path="/tmp/fixture", branch="topic", sha="a" * 40, landed=True, pushed_sha="a" * 40, detail="", notes=""
        )
        job = PushJob("1660", ticket.pk, "SUCCESSFUL", timezone.now(), timezone.now(), (landed,), "")

        drain.run(Verdict(ticket, Kind.STRANDED, "pushed", push=job))

        ticket.refresh_from_db()
        assert not {"push", "remote", "checkout"} & set((ticket.extra or {}).get(RECOVERY_KEY, {}))

    def test_a_landed_push_restores_the_budgets_of_a_ticket_that_is_still_being_worked(self) -> None:
        ticket = _started(1661, state=Ticket.State.CODED)
        acted = timezone.now() - dt.timedelta(hours=2)
        spent = {"retries": 3, "debugging": 1, "after": (acted + RETRY_COOLDOWN).isoformat()}
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"push": spent, "remote": spent, "checkout": spent, "gate": spent}})
        landed = Push(
            path="/tmp/fixture", branch="topic", sha="a" * 40, landed=True, pushed_sha="a" * 40, detail="", notes=""
        )
        job = PushJob("1661", ticket.pk, "SUCCESSFUL", timezone.now(), timezone.now(), (landed,), "")

        with patch("teatree.started_tickets.recovery.PushJob.latest", return_value=job):
            recovery.reset_completed(ticket)

        ticket.refresh_from_db()
        assert set(ticket.extra[RECOVERY_KEY]) == {"gate"}

    def test_a_push_that_landed_before_the_failure_restores_nothing(self) -> None:
        ticket = _started(1662, state=Ticket.State.CODED)
        acted = timezone.now()
        spent = {"retries": 3, "debugging": 1, "after": (acted + RETRY_COOLDOWN).isoformat()}
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"push": spent, "remote": spent, "checkout": spent}})
        landed = Push(
            path="/tmp/fixture", branch="topic", sha="a" * 40, landed=True, pushed_sha="a" * 40, detail="", notes=""
        )
        earlier = acted - dt.timedelta(hours=1)
        job = PushJob("1662", ticket.pk, "SUCCESSFUL", earlier, earlier, (landed,), "")

        with patch("teatree.started_tickets.recovery.PushJob.latest", return_value=job):
            recovery.reset_completed(ticket)

        ticket.refresh_from_db()
        assert set(ticket.extra[RECOVERY_KEY]) == {"push", "remote", "checkout"}

    @pytest.mark.usefixtures("_slot")
    def test_a_finished_debugging_task_earns_one_push_retry_that_spends_no_retry(self) -> None:
        ticket = stranded(self.slot, 1663, Ticket.State.CODED)
        investigation = _failed(ticket, "debugging", error="looked into the push refusal")
        Task.objects.filter(pk=investigation.pk).update(status=Task.Status.COMPLETED)
        TaskAttempt.objects.create(task=investigation, ended_at=timezone.now(), exit_code=0)
        clock = {"now": timezone.now()}
        ticket.merge_extra(
            set_keys={
                RECOVERY_KEY: {
                    "push": {
                        "retries": 3,
                        "debugging": 1,
                        "after": (clock["now"] - dt.timedelta(hours=1)).isoformat(),
                        "task": investigation.pk,
                        "task_kind": "debugging",
                        "failure": "gate refused",
                    }
                }
            }
        )
        refused = Push(
            path=str(self.slot.path),
            branch=BRANCH,
            sha=self.slot.local_head,
            landed=False,
            pushed_sha="",
            detail="gate refused",
            notes="",
        )
        failed_at = clock["now"] - dt.timedelta(hours=2)
        verdict = Verdict(
            ticket,
            Kind.STRANDED,
            "push refused",
            push=PushJob("1663", ticket.pk, "SUCCESSFUL", failed_at, failed_at, (refused,), ""),
        )
        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock["now"]),
            patch("teatree.started_tickets.push_job.queue", return_value="queued") as queue,
        ):
            drain.run(verdict)
            queue.assert_called_once()
            ticket.refresh_from_db()
            push = ticket.extra[RECOVERY_KEY]["push"]
            assert (push["retries"], push["debugging"]) == (3, 1)
            assert "task_kind" not in push

            clock["now"] += dt.timedelta(minutes=31)
            drain.run(verdict)

        queue.assert_called_once()
        ticket.refresh_from_db()
        assert ticket.extra[RECOVERY_KEY]["push"]["debugging"] == 2
        assert [pending.phase for pending in _pending(ticket)] == ["debugging"]

    def test_unreadable_remote_retries_then_debugs_and_parks_without_a_card(self) -> None:
        ticket = _started(1660, state=Ticket.State.CODED)
        verdict = Verdict(ticket, Kind.UNREADABLE, "Could not resolve host")
        now = timezone.now()
        with patch("django.utils.timezone.now", side_effect=lambda: now):
            drain.run(verdict)
            for attempt in range(1, 7):
                now += dt.timedelta(minutes=31)
                drain.run(verdict)
                if attempt > 3:
                    assert _fail_pending(ticket, verdict.reason).phase == "debugging"
                assert _owner_questions() == []
            now += dt.timedelta(minutes=31)
            drain.run(verdict)
            drain.run(verdict)
        ticket.refresh_from_db()
        assert ticket.context.count("Operational recovery exhausted") == 1
        assert ticket.extra[RECOVERY_KEY]["remote"]["retries"] == 3
        assert DeferredQuestion.internal_pending().count() == 1


class TestOperationalBacklogNeverNags(TestCase):
    def test_product_permission_question_is_delivered_by_the_drain(self) -> None:
        row = DeferredQuestion.record(
            "Should customers see permission denied or account not found?",
            card=_card(AdminDecision.PRODUCT_SCOPE),
            composed=True,
            dedupe_marker="planning:1:permission",
        )
        backend = _backend()

        assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=backend) == (1, 1)

        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert row.slack_ts

    def test_a_factory_ask_is_withheld_whatever_decision_the_factory_recorded_on_it(self) -> None:
        for number, decision in enumerate((AdminDecision.ARCHITECTURE, AdminDecision.PRODUCT_SCOPE), start=1804):
            with self.subTest(decision=decision):
                row = DeferredQuestion.record(
                    "What should the factory do with the started ticket?",
                    dedupe_marker=f"factory-ask:{number}:halt:0",
                    card=_card(decision),
                    composed=True,
                )
                row.evidence |= {"failure": "gate-refused: refused the push: secret"}
                row.save(update_fields=["evidence"])

                assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=_backend()) == (0, 0)

                row.refresh_from_db()
                assert row.audience == DeferredQuestion.Audience.INTERNAL
                assert not row.slack_ts

    def test_escalated_access_request_keeps_its_owner_route(self) -> None:
        ticket = _started(1806)
        asker = _failed(ticket, "planning")
        Task.objects.filter(pk=asker.pk).update(status=Task.Status.CLAIMED)
        asker.refresh_from_db()
        request = record_request(asker, kind=AdminDecision.CREDENTIALS, message="Missing access to the repository")
        DeferredQuestion.objects.filter(pk=request.pk).update(
            created_at=timezone.now() - ESCALATION_DEADLINE - dt.timedelta(minutes=1)
        )
        assert settle_request(request)
        row = DeferredQuestion.objects.get(dedupe_marker=f"esc-owner:{request.pk}")
        row.composed_at = timezone.now()
        row.save(update_fields=["composed_at"])

        assert drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=_backend()) == (1, 1)

        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert row.slack_ts
        assert _outcome_of(ticket).kind == "busy"
        ticket.refresh_from_db()
        assert RECOVERY_KEY not in ticket.extra

    def test_a_preexisting_operational_card_enters_recovery_instead_of_blocking_its_ticket(self) -> None:
        ticket = _started(1699)
        asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=0, problem="push refused: gate unavailable")

        outcome = _outcome_of(ticket)

        assert "cooling down" in outcome.action
        assert _pending(ticket) == []
        ticket.refresh_from_db()
        assert ticket.extra[RECOVERY_KEY]["push"]["retries"] == 0

    def test_existing_operational_owner_rows_are_filtered_before_the_nag_loop(self) -> None:
        now = dt.datetime(2026, 10, 13, 10, 0, tzinfo=dt.UTC)  # inside the owner's business hours
        operational = []
        for number, (_cause, failure) in enumerate(CAUSES, start=1700):
            ticket = _started(number)
            row = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=number, problem="A run stopped.")
            row.evidence["failure"] = failure
            row.slack_ts = str((now - dt.timedelta(hours=3)).timestamp())
            row.slack_channel = "D-OWNER"
            row.composed_at = now
            row.save()
            operational.append(row)
        backend = _backend()

        assert reask_escalated_questions(user_id="U0OWNER", backend=backend, now=now) == (0, 0)

        backend.post_message.assert_not_called()
        for row in operational:
            row.refresh_from_db()
            assert row.audience == DeferredQuestion.Audience.INTERNAL
        control = DeferredQuestion.record(
            "Which product design should we use?",
            card=_card(),
            composed=True,
            slack_channel="D-OWNER",
            slack_ts=str((now - dt.timedelta(hours=5)).timestamp()),
        )
        assert reask_escalated_questions(user_id="U0OWNER", backend=backend, now=now) == (1, 1)
        assert backend.post_message.call_args.kwargs["thread_ts"] == control.slack_ts

    def test_architecture_and_business_questions_remain_owner_cards(self) -> None:
        for decision in (AdminDecision.ARCHITECTURE, AdminDecision.PRODUCT_SCOPE):
            with self.subTest(decision=decision):
                row = DeferredQuestion.record(
                    "Which product design should we use?", card=replace(_card(), decision=decision)
                )
                assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
                assert row.evidence["decision"] == decision


REAPED = "lease_expired: lease held by task-worker expired without a heartbeat and was reaped"
COLLEAGUE_ISSUE = "https://gitlab.com/example-group/example-client/-/issues/73"


def _parked_on_gate(number: int) -> Ticket:
    ticket = _started(number, state=Ticket.State.CODED)
    _failed(ticket, "testing", error="gate refusal: denied")
    recovery.park(ticket, "gate", "gate refusal: denied")
    ticket.refresh_from_db()
    assert ticket.extra[RECOVERY_KEY]["gate"]["parked"] is True
    return ticket


_SIMPLE_WAY = "Go the simple way"


def _owner_card(ticket: Ticket, *, about: CardSubject | None = None, parked: bool = False) -> DeferredQuestion:
    task = ticket.tasks.order_by("-pk").first()
    return DeferredQuestion.record(
        "Which way should the widget rollout go?",
        card=replace(
            _card(AdminDecision.ARCHITECTURE),
            about=about or CardSubject.factory("The widget rollout"),
            options=(
                CardOption(_SIMPLE_WAY, "I build the simple way.", recommended=True),
                CardOption("Stop here", "I leave it as it is."),
            ),
        ),
        task_session=task.session,
        parked_task=task if parked else None,
    )


def _parked_on_colleague_issue(number: int) -> tuple[Ticket, DeferredQuestion]:
    ticket = _started(number, state=Ticket.State.CODED)
    _failed(ticket, "testing", error="gate refusal: denied")
    asked = _owner_card(ticket, about=CardSubject.issue(COLLEAGUE_ISSUE, "Decision loading"), parked=True)
    recovery.park(ticket, "gate", "gate refusal: denied")
    ticket.refresh_from_db()
    return ticket, asked


_FORGE_STATES = {IssueOpenState.CLOSED: "closed", IssueOpenState.OPEN: "opened", IssueOpenState.UNKNOWN: "weird"}


def _issue_reads(state: IssueOpenState, *, closed_at: dt.datetime | None = None) -> AbstractContextManager[MagicMock]:
    provider = MagicMock()
    provider.get_code_host_for_url.return_value.get_issue.return_value = {
        "state": _FORGE_STATES[state],
        "closed_at": (closed_at or timezone.now()).isoformat(),
    }
    return patch("teatree.started_tickets.waits.get_backend_provider", return_value=provider)


def _issue_read_url(read: MagicMock) -> str:
    return read.return_value.get_code_host_for_url.call_args.args[1]


_CLOSE_IT = "Will you close the stale-decision-responses issue in GitLab yourself?"


def _parked_before_the_blocker_was_recorded(number: int) -> Ticket:
    """An access park left by a build that stamped no blocker: the colleague issue rides only on a session card."""
    ticket = _started(number, state=Ticket.State.TESTED)
    _failed(ticket, "coding", error="credentials missing")
    _owner_card(ticket, about=CardSubject.issue(COLLEAGUE_ISSUE, "Decision loading"))
    recovery.park(ticket, "access", _CLOSE_IT)
    ticket.refresh_from_db()
    state = {key: value for key, value in recovery.states(ticket)["access"].items() if key in {"retries", "parked"}}
    ticket.merge_extra(set_keys={RECOVERY_KEY: {"access": {**state, "failure": _CLOSE_IT}}})
    return ticket


def _still_parked(ticket: Ticket) -> bool:
    ticket.refresh_from_db()
    return any(state.get("parked") for state in recovery.states(ticket).values())


class TestAParkIsReleasedOnceItsBlockerIsGone(TestCase):
    def test_a_tapped_option_on_the_tickets_card_releases_it_with_a_fresh_budget_and_free_text_never(self) -> None:
        ticket = _parked_on_gate(1900)
        [card] = DeferredQuestion.objects.filter(dedupe_marker=f"factory-recovery:{ticket.pk}:gate")
        card.apply_answer("Try it again, the gate is fixed.", resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        sweep()
        assert _still_parked(ticket)
        _owner_card(ticket).apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)

        outcome = _outcome_of(ticket)

        assert not _still_parked(ticket), outcome.action
        assert "factory::parked" not in ticket.extra.get("labels", [])
        assert "Operational recovery released (gate)" in ticket.context

    def test_a_park_card_answered_before_a_later_park_does_not_release_it(self) -> None:
        ticket = _parked_on_gate(1909)
        _owner_card(ticket).apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        sweep()
        assert not _still_parked(ticket)
        with patch("django.utils.timezone.now", return_value=timezone.now() + dt.timedelta(minutes=5)):
            recovery.park(ticket, "gate", "gate refusal: denied")
            sweep()

        assert _still_parked(ticket)

    def test_a_park_card_answered_by_an_agent_or_by_reuse_keeps_the_park(self) -> None:
        ticket = _parked_on_gate(1912)
        [card] = DeferredQuestion.objects.filter(dedupe_marker=f"factory-recovery:{ticket.pk}:gate")
        card.apply_answer("Try it again.", resolved_via=DeferredQuestion.ResolvedVia.AGENT)

        sweep()

        assert _still_parked(ticket)

    def test_an_admin_answer_on_any_card_of_the_ticket_after_the_park_releases_it(self) -> None:
        ticket = _parked_on_gate(1901)
        card = _owner_card(ticket)
        card.apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        sweep()

        assert not _still_parked(ticket)
        [park_card] = DeferredQuestion.objects.filter(
            dedupe_marker=f"{RELEASED_MARKER_PREFIX}factory-recovery:{ticket.pk}:gate"
        )
        assert park_card.dismissed_at is not None

    def test_an_answer_older_than_the_park_or_given_by_policy_keeps_it_parked(self) -> None:
        ticket = _started(1902, state=Ticket.State.CODED)
        _failed(ticket, "testing", error="gate refusal: denied")
        _owner_card(ticket).apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        later = timezone.now() + dt.timedelta(minutes=5)
        with patch("django.utils.timezone.now", return_value=later):
            recovery.park(ticket, "gate", "gate refusal: denied")
        with patch("django.utils.timezone.now", return_value=later + dt.timedelta(minutes=1)):
            _owner_card(ticket).apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.POLICY)
            sweep()

        assert _still_parked(ticket)

    def test_a_park_recorded_without_its_time_is_dated_by_its_park_card(self) -> None:
        ticket = _parked_on_gate(1903)
        state = dict(recovery.states(ticket)["gate"])
        state.pop("parked_at")
        ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {"gate": state}})
        _owner_card(ticket).apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)

        sweep()

        assert not _still_parked(ticket)

    def test_the_issue_recorded_at_the_park_once_closed_releases_it(self) -> None:
        ticket, _asked = _parked_on_colleague_issue(1904)
        assert recovery.states(ticket)["gate"]["blocking_issue"] == COLLEAGUE_ISSUE
        with _issue_reads(IssueOpenState.CLOSED) as read:
            sweep()

        assert _issue_read_url(read) == COLLEAGUE_ISSUE
        assert not _still_parked(ticket)
        [park_card] = DeferredQuestion.objects.filter(
            dedupe_marker=f"{RELEASED_MARKER_PREFIX}factory-recovery:{ticket.pk}:gate"
        )
        assert park_card.dismissed_at is not None

    def test_a_park_whose_state_names_no_issue_is_released_once_the_issue_its_tickets_card_names_closes(self) -> None:
        ticket = _parked_before_the_blocker_was_recorded(1915)
        assert "blocking_issue" not in recovery.states(ticket)["access"]

        with _issue_reads(IssueOpenState.CLOSED) as read:
            sweep()

        assert _issue_read_url(read) == COLLEAGUE_ISSUE
        assert not _still_parked(ticket)
        assert "the issue its access park waited on is closed" in ticket.context

    def test_control_an_issue_closed_before_the_park_keeps_it_parked(self) -> None:
        ticket = _parked_before_the_blocker_was_recorded(1916)

        with _issue_reads(IssueOpenState.CLOSED, closed_at=timezone.now() - dt.timedelta(days=1)) as read:
            sweep()

        assert _issue_read_url(read) == COLLEAGUE_ISSUE
        assert _still_parked(ticket)

    def test_an_unreadable_or_open_issue_keeps_the_park_and_is_read_once_per_cooldown(self) -> None:
        for number, state in enumerate((IssueOpenState.UNKNOWN, IssueOpenState.OPEN), start=1905):
            with self.subTest(state=state):
                ticket, _asked = _parked_on_colleague_issue(number)
                with _issue_reads(state) as read:
                    sweep()
                    sweep()

                assert _still_parked(ticket)
                assert read.call_count == 1

    def test_an_issue_named_only_by_a_later_card_is_never_read(self) -> None:
        ticket = _parked_on_gate(1913)
        _owner_card(ticket, about=CardSubject.issue(COLLEAGUE_ISSUE, "Decision loading"), parked=True)
        with _issue_reads(IssueOpenState.CLOSED) as read:
            sweep()

        read.assert_not_called()
        assert _still_parked(ticket)

    def test_a_park_charged_to_a_run_killed_from_outside_is_released(self) -> None:
        ticket = _started(1907, state=Ticket.State.CODED)
        reaped = _failed(ticket, "testing", error="the run stopped")
        TaskAttempt.objects.filter(task=reaped).update(failure_kind="lease_expired")
        ticket.merge_extra(
            set_keys={
                RECOVERY_KEY: {
                    "access": {"retries": 3, "debugging": 0, "parked": True, "task": reaped.pk, "task_kind": "resume"}
                }
            }
        )

        sweep()

        assert not _still_parked(ticket)

    def test_a_run_whose_text_only_reads_like_a_reap_keeps_the_park(self) -> None:
        ticket = _started(1914, state=Ticket.State.CODED)
        quoted = _failed(ticket, "testing", error=REAPED)
        TaskAttempt.objects.filter(task=quoted).update(failure_kind="unclassified")
        ticket.merge_extra(
            set_keys={
                RECOVERY_KEY: {
                    "access": {"retries": 3, "debugging": 0, "parked": True, "task": quoted.pk, "task_kind": "resume"}
                }
            }
        )

        sweep()

        assert _still_parked(ticket)

    def test_unpark_is_the_one_release_and_spares_a_hold_label_a_person_set(self) -> None:
        ticket = _started(1908, state=Ticket.State.CODED)
        ticket.merge_extra(set_keys={"labels": ["status::on-hold"]})
        _failed(ticket, "testing", error="gate refusal: denied")
        recovery.park(ticket, "gate", "gate refusal: denied")

        assert parks.unpark(ticket, "an admin answered the stalled card") == ["gate"]
        assert parks.unpark(ticket, "again") == []

        ticket.refresh_from_db()
        assert "gate" not in recovery.states(ticket)
        assert ticket.extra["labels"] == ["status::on-hold"]


class TestAPushParkEndsOnceTheForgeHoldsTheWork(TestCase):
    @pytest.fixture(autouse=True)
    def _slot(self, tmp_path: Path) -> None:
        self.slot = Slot.build(tmp_path)

    def _parked_on_push(self, number: int) -> Ticket:
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        recovery.park(ticket, "push", "push refused: the push gate refused this branch")
        assert _still_parked(ticket)
        return ticket

    def test_the_park_is_released_and_exactly_one_next_phase_task_is_minted(self) -> None:
        ticket = self._parked_on_push(1920)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        sweep()
        sweep()

        assert not _still_parked(ticket)
        assert [task.phase for task in ticket.tasks.filter(status__in=Task.Status.active())] == ["testing"]
        assert "the forge now holds every commit" in ticket.context

    def test_control_a_branch_still_ahead_of_the_forge_keeps_the_park(self) -> None:
        ticket = self._parked_on_push(1921)

        sweep()

        assert _still_parked(ticket)

    def test_control_a_park_for_another_cause_is_not_released_by_a_published_branch(self) -> None:
        ticket = stranded(self.slot, 1922, Ticket.State.CODED)
        recovery.park(ticket, "gate", "gate refusal: denied")
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        sweep()

        assert _still_parked(ticket)

    def test_a_ticket_whose_wait_ended_over_a_pushed_branch_gets_its_next_step_and_is_not_retired(self) -> None:
        ticket = stranded(self.slot, 1923, Ticket.State.TESTED)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        ended = timezone.now() - dt.timedelta(minutes=1)
        ticket.record_wait("waits to be delivered inside one merge request per topic", until=ended, set_by="example")

        with patch("teatree.started_tickets.ended_wait.start_on_standing_yes", return_value=True):
            sweep()
            sweep()

        ticket.refresh_from_db()
        assert ticket.state != Ticket.State.IGNORED
        assert ticket.tasks.filter(status__in=Task.Status.active()).count() == 1


def _park_cards(ticket: Ticket, cause: str = "gate") -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker=f"factory-recovery:{ticket.pk}:{cause}").order_by("pk"))


def _parked_with_its_card_dismissed(number: int) -> Ticket:
    """A park whose card a drain closed because the ticket's merge request merged: the shape left on seven tickets."""
    ticket = _parked_on_gate(number)
    PullRequest.objects.create(
        ticket=ticket, url=f"{ticket.issue_url}/mr", repo="r", iid=str(number), state=PullRequest.State.MERGED
    )
    drain_pending_questions()
    [dismissed] = _park_cards(ticket)
    assert dismissed.dismissed_at is not None
    return ticket


class TestAParkWhoseCardWasClosedStaysVisible(TestCase):
    def test_the_sweep_records_the_park_card_again_and_the_drain_leaves_it_open(self) -> None:
        ticket = _parked_with_its_card_dismissed(1920)
        parked_at = recovery.states(ticket)["gate"]["parked_at"]

        sweep()
        drain_pending_questions()
        sweep()

        assert _still_parked(ticket)
        dismissed, again = _park_cards(ticket)
        assert again.is_pending
        assert again.audience == DeferredQuestion.Audience.INTERNAL
        assert again.question == dismissed.question
        assert recovery.states(ticket)["gate"]["parked_at"] == parked_at
        assert "Operational recovery exhausted (gate)" in ticket.context
        assert ticket.context.count("Operational recovery exhausted (gate)") == 1

    def test_a_park_dated_only_by_its_closed_card_keeps_that_date_so_a_later_admin_answer_releases_it(self) -> None:
        ticket = _parked_on_gate(1921)
        [card] = _park_cards(ticket)
        card.mark_stale("closed by a sweep", resolver_id="tests")
        state = {key: value for key, value in recovery.states(ticket)["gate"].items() if key != "parked_at"}
        ticket.merge_extra(set_keys={RECOVERY_KEY: {"gate": state}})
        _owner_card(ticket).apply_answer(_SIMPLE_WAY, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)

        with patch("django.utils.timezone.now", return_value=timezone.now() + dt.timedelta(minutes=5)):
            sweep()

        assert not _still_parked(ticket)

    def test_a_park_card_an_admin_answered_is_not_raised_again_under_its_marker(self) -> None:
        ticket = _parked_on_gate(1923)
        [card] = _park_cards(ticket)
        card.apply_answer("Keep it off and go on.", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        sweep()
        sweep()

        assert _still_parked(ticket)
        assert [row.pk for row in _park_cards(ticket)] == [card.pk]

    def test_control_a_merged_ticket_gets_no_park_card_again(self) -> None:
        ticket = _parked_with_its_card_dismissed(1922)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)

        sweep()

        assert [card.is_pending for card in _park_cards(ticket)] == [False]


class TestARunKilledFromOutsideIsAnInterruption(TestCase):
    def test_a_reaped_access_resume_spends_no_access_budget_and_never_parks_on_access(self) -> None:
        ticket = _started(1910, state=Ticket.State.CODED)
        reaped = _failed(ticket, "testing", error=REAPED)
        TaskAttempt.objects.filter(task=reaped).update(failure_kind="lease_expired")
        ticket.merge_extra(
            set_keys={
                RECOVERY_KEY: {
                    "access": {
                        "retries": 1,
                        "debugging": 0,
                        "task": reaped.pk,
                        "task_kind": "resume",
                        "failure": "How should the fix get its browser check?",
                    }
                }
            }
        )
        verdict = Verdict(ticket, Kind.HALTED, REAPED, phase="testing")

        assert recovery.halt_cause(verdict)[0] == recovery.INTERRUPTION
        now = timezone.now()
        with patch("django.utils.timezone.now", side_effect=lambda: now):
            for _ in range(4):
                _outcome_of(ticket)
                now += dt.timedelta(minutes=31)

        ticket.refresh_from_db()
        access = ticket.extra[RECOVERY_KEY]["access"]
        assert access["retries"] == 1
        assert "parked" not in access
        assert recovery.INTERRUPTION in ticket.extra[RECOVERY_KEY]
        assert not DeferredQuestion.objects.filter(dedupe_marker=f"factory-recovery:{ticket.pk}:access").exists()

    def test_the_inherited_failure_text_never_grows_from_pass_to_pass(self) -> None:
        ticket = _started(1911, state=Ticket.State.CODED)
        debugging = _failed(ticket, "debugging", error="the investigation could not finish")
        ticket.merge_extra(
            set_keys={
                RECOVERY_KEY: {
                    "push": {
                        "retries": 3,
                        "debugging": 1,
                        "task": debugging.pk,
                        "task_kind": "debugging",
                        "failure": "push refused: the gate refused this branch",
                    }
                }
            }
        )
        verdict = Verdict(ticket, Kind.HALTED, "the investigation could not finish", phase="testing")

        cause, first = recovery.halt_cause(verdict)
        state = {**recovery.states(ticket)["push"], "failure": first}
        ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {"push": state}})
        _, second = recovery.halt_cause(verdict)

        assert cause == "push"
        assert second == first
        assert first.count("Debugging stopped") == 1


class TestABlockedTicketCardReachesTheAdmin(TestCase):
    def test_a_blocked_card_quoting_an_operational_failure_is_never_refused_as_recovery_noise(self) -> None:
        number = 1920
        for marker in ("blocked:{pk}:repeat:0123456789ab",):
            for decision in (AdminDecision.PRODUCT_SCOPE, AdminDecision.ARCHITECTURE, AdminDecision.CREDENTIALS):
                with self.subTest(marker=marker, decision=decision):
                    number += 1
                    ticket = _parked_on_gate(number)
                    row = DeferredQuestion.record(
                        "How should I go on with the ticket that has not moved for two hours?",
                        dedupe_marker=marker.format(pk=ticket.pk),
                        card=_card(decision),
                        evidence={"failure": "Operational recovery exhausted (access): missing access, push refused"},
                    )

                    assert recovery.owner_question_problems(row) == []


class TestAnOperationalParkIsSetAsideLikeABlockedStep(TestCase):
    def test_its_work_is_asked_to_be_saved_on_the_forge_and_it_joins_the_blocked_work_list(self) -> None:
        ticket = _started(8801, state=Ticket.State.CODED)
        _failed(ticket, "testing", error="gate refusal: denied")

        with patch("teatree.core.models.blocked_work.request_landing") as landing:
            recovery.park(ticket, "gate", "gate refusal: denied")

        [parked_task] = [call.args[0] for call in landing.call_args_list]
        assert parked_task.ticket == ticket
        [listed] = blocked_work()
        assert listed.ticket == ticket
        assert "gate refusal: denied" in listed.blocks
        assert listed.unblocks == "its cause is fixed or an admin retires it"


class TestInvestigatingAParkedReview(TestCase):
    def test_a_review_without_an_available_harness_keeps_its_park(self) -> None:
        ticket = _reviewer(8896, reviewed_sha="f" * 40)
        _authors_pr(8896)
        reason = "No available harness among the candidates"
        failed = _failed(ticket, "reviewing", error=reason)
        Task.objects.filter(pk=failed.pk).update(failure_kind=FailureKind.UNCLASSIFIED)
        recovery.park(ticket, "review", reason)
        with (
            _forge_says("open"),
            patch("teatree.core.models.ticket_review_admission.get_resolver", return_value=lambda _: AdmissionFacts()),
        ):
            ParkedTicketQuestionScanner().scan()

        assert _pending(ticket) == []
        assert _park_cards(ticket, "review")[0].is_pending

    def test_an_unclassified_review_gets_one_investigation_in_its_own_role(self) -> None:
        ticket = _reviewer(8891, reviewed_sha="a" * 40)
        _authors_pr(8891)
        failed = _failed(ticket, "reviewing", error="The report could not be completed.")
        recovery.park(ticket, "review", "The report could not be completed.")
        scanner = ParkedTicketQuestionScanner()

        with (
            _forge_says("open"),
            patch("teatree.core.models.ticket_review_admission.get_resolver", return_value=lambda _: AdmissionFacts()),
        ):
            scanner.scan()
            scanner.scan()

        [retry] = _pending(ticket)
        assert (retry.phase, retry.parent_task_id) == ("reviewing", failed.pk)
        assert "investigate" in retry.execution_reason.lower()
        assert not _owner_questions()
        assert not set_aside_cards().filter(parked_task__ticket=ticket).exists()
        _fail_pending(ticket, "The report still could not be completed.")
        ticket.refresh_from_db()
        recovery.park(ticket, "review", "The report still could not be completed.")
        with _forge_says("open"):
            scanner.scan()
        assert _pending(ticket) == []

    def test_a_review_investigation_that_stopped_before_its_first_attempt_cannot_restart_itself(self) -> None:
        ticket = _reviewer(8894, reviewed_sha="d" * 40)
        _authors_pr(8894)
        _failed(ticket, "reviewing", error="The report could not be completed.")
        recovery.park(ticket, "review", "The report could not be completed.")
        scanner = ParkedTicketQuestionScanner()
        with (
            _forge_says("open"),
            patch("teatree.core.models.ticket_review_admission.get_resolver", return_value=lambda _: AdmissionFacts()),
        ):
            scanner.scan()
            [retry] = _pending(ticket)
            assert not retry.attempts.exists()
            Task.objects.filter(pk=retry.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.UNCLASSIFIED)
            ticket.refresh_from_db()
            recovery.park(ticket, "review", "The investigation stopped.")
            scanner.scan()

        assert _pending(ticket) == []
        assert _park_cards(ticket, "review")[0].is_pending

    def test_an_admin_retirement_during_the_forge_read_prevents_a_review_restart(self) -> None:
        ticket = _reviewer(8895, reviewed_sha="e" * 40)
        _authors_pr(8895)
        _failed(ticket, "reviewing", error="The report could not be completed.")
        recovery.park(ticket, "review", "The report could not be completed.")
        scanner = ParkedTicketQuestionScanner()
        with _forge_says("unknown"):
            scanner.scan()
        shown = DeferredQuestion.owner_pending().get(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
        assert shown.mark_mirrored(channel="D1", slack_ts="1.0")

        def answer_while_reading(_ticket: Ticket) -> str:
            DeferredQuestion.objects.filter(pk=shown.pk).update(
                answered_at=timezone.now(), answer_text="Retire them", resolved_via=DeferredQuestion.ResolvedVia.SLACK
            )
            return "open"

        with (
            patch("teatree.core.factory.parked_tickets.read_review_pr_state", side_effect=answer_while_reading),
            patch("teatree.core.models.ticket_review_admission.get_resolver", return_value=lambda _: AdmissionFacts()),
        ):
            scanner.scan()

        assert _pending(ticket) == []
        assert _park_cards(ticket, "review")[0].is_pending

    def test_a_second_hold_keeps_both_parks_and_the_investigation_unspent(self) -> None:
        ticket = _reviewer(8893, reviewed_sha="c" * 40)
        _authors_pr(8893)
        _failed(ticket, "reviewing", error="The report could not be completed.")
        recovery.park(ticket, "review", "The report could not be completed.")
        recovery.park(ticket, "access", "The project is inaccessible.")

        with _forge_says("open"):
            ParkedTicketQuestionScanner().scan()

        assert _pending(ticket) == []
        assert set_aside_cards().filter(parked_task__ticket=ticket).count() == 2

    def test_an_unreadable_review_keeps_its_park(self) -> None:
        ticket = _reviewer(8892, reviewed_sha="b" * 40)
        _authors_pr(8892)
        _failed(ticket, "reviewing", error="The report could not be completed.")
        recovery.park(ticket, "review", "The report could not be completed.")

        with _forge_says("unknown"):
            ParkedTicketQuestionScanner().scan()

        assert _pending(ticket) == []
        assert _park_cards(ticket, "review")[0].is_pending


class TestTryThemAgainReleasesAnOperationalPark(TestCase):
    def test_a_list_cannot_release_a_new_task_parked_since_the_card_was_delivered(self) -> None:
        changed = _parked_on_gate(8896)
        retained = _parked_on_gate(8897)
        scanner = ParkedTicketQuestionScanner()
        scanner.scan()
        shown = DeferredQuestion.owner_pending().get(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
        assert shown.mark_mirrored(channel="D1", slack_ts="1.0")
        parks.unpark(changed, "The original step recovered.")
        newer = _failed(changed, "testing", error="gate refusal: denied")
        recovery.park(changed, "gate", "A later step stopped.")
        assert set_aside_cards().filter(parked_task=newer).exists()
        scanner.scan()
        DeferredQuestion.objects.filter(pk=shown.pk).update(
            answered_at=timezone.now(), answer_text=TRY_AGAIN_ANSWER, resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        scanner.scan()

        assert set_aside_cards().filter(parked_task=newer).exists()
        assert not set_aside_cards().filter(parked_task__ticket=retained).exists()

    def test_the_ticket_leaves_the_list_only_because_its_park_is_released(self) -> None:
        ticket = _parked_on_gate(8804)
        scanner = ParkedTicketQuestionScanner()
        scanner.scan()
        [list_card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
        DeferredQuestion.objects.filter(pk=list_card.pk).update(
            answered_at=timezone.now(),
            answer_text=TRY_AGAIN_ANSWER,
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
        )

        scanner.scan()

        ticket.refresh_from_db()
        assert not recovery.states(ticket).get("gate", {}).get("parked")
        assert not set_aside_cards().filter(parked_task__ticket=ticket).exists()
        assert ticket.pk not in {task.ticket_id for task in listed_tasks()}
