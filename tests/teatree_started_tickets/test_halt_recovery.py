import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import NOOP_OVER_COMPLETED_MARKER, Session, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.question_heal import HALT_LANE_RECOVERED, HEAL_CHECKS, live_owner_questions, withdraw_healed
from teatree.loop.question_drain import drain_pending_questions
from teatree.started_tickets import asks, halt_diagnostics, ladder
from teatree.started_tickets.verdict import Kind, Verdict

_OVERLAY = "t3-teatree"
_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/{}"
_CORE_CHECKS = ("provision_healed", "phase_wedge_healed", "subject_terminal", "waiver_obsolete", "tick_timeout_healed")


def _attempt(ticket: Ticket, phase: str, *, ok: bool, minutes_ago: int) -> TaskAttempt:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    status = Task.Status.COMPLETED if ok else Task.Status.FAILED
    task = Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)
    attempt = TaskAttempt.objects.create(
        task=task, ended_at=timezone.now(), exit_code=0 if ok else 1, error="" if ok else "the review found a defect"
    )
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - dt.timedelta(minutes=minutes_ago))
    return attempt


def _ticket(number: int) -> Ticket:
    return Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.CODED,
        overlay=_OVERLAY,
        issue_url=_ISSUE.format(number),
        short_description="The widget rollout plan",
    )


def _halt_card(ticket: Ticket, halted: TaskAttempt) -> DeferredQuestion:
    verdict = Verdict(ticket, Kind.HALTED, "it stopped again", "testing", anchor_pk=halted.pk)
    ladder.ask(
        verdict, asks.AskKind.HALT, problem="\n".join(("it stopped again", *halt_diagnostics.failure_lines(verdict)))
    )
    return DeferredQuestion.objects.get(dedupe_marker=asks.ask_marker(ticket, asks.AskKind.HALT, halted.pk))


def _is_pending(question: DeferredQuestion) -> bool:
    question.refresh_from_db()
    return question.dismissed_at is None


class TestAHaltCardClearsOnlyWhenItsOwnPhaseRanToSuccess(TestCase):
    def test_the_owner_backlog_withdraws_a_halt_card_whose_phase_later_succeeded(self) -> None:
        ticket = _ticket(1)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        _attempt(ticket, "testing", ok=True, minutes_ago=10)

        assert live_owner_questions() == []

        card.refresh_from_db()
        assert card.dismissed_at is not None
        assert card.audits.get(resolver_id=HALT_LANE_RECOVERED)

    def test_a_success_followed_by_a_newer_failure_leaves_the_card_pending(self) -> None:
        ticket = _ticket(3)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        _attempt(ticket, "testing", ok=True, minutes_ago=20)
        _attempt(ticket, "testing", ok=False, minutes_ago=10)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_success_in_another_phase_leaves_a_factory_ask_halt_card_pending(self) -> None:
        ticket = _ticket(15)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        _attempt(ticket, "coding", ok=True, minutes_ago=10)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_success_older_than_a_core_stall_card_leaves_it_pending(self) -> None:
        ticket = _ticket(4)
        _attempt(ticket, "testing", ok=True, minutes_ago=50)
        stalled = DeferredQuestion.record("testing stalled", dedupe_marker=f"repair-stall:{ticket.pk}:testing")

        assert withdraw_healed([stalled]) == [stalled]
        assert _is_pending(stalled)

    def test_a_success_that_asked_the_owner_something_leaves_the_card_pending(self) -> None:
        ticket = _ticket(5)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        asked = _attempt(ticket, "testing", ok=True, minutes_ago=10)
        TaskAttempt.objects.filter(pk=asked.pk).update(result={"needs_user_input": True})

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_success_that_stood_in_for_finished_work_leaves_the_card_pending(self) -> None:
        ticket = _ticket(12)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        stood_in = _attempt(ticket, "testing", ok=True, minutes_ago=10)
        TaskAttempt.objects.filter(pk=stood_in.pk).update(result={"summary": f"done. {NOOP_OVER_COMPLETED_MARKER}"})

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_success_whose_task_did_not_complete_leaves_the_card_pending(self) -> None:
        ticket = _ticket(13)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        unfinished = _attempt(ticket, "testing", ok=True, minutes_ago=10)
        Task.objects.filter(pk=unfinished.task_id).update(status=Task.Status.FAILED)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_success_whose_task_still_holds_a_pending_parked_question_leaves_the_card_pending(self) -> None:
        ticket = _ticket(16)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        parked = _attempt(ticket, "testing", ok=True, minutes_ago=10)
        DeferredQuestion.record("which database should it use?", parked_task=parked.task)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_halt_card_whose_halted_attempt_is_not_this_tickets_stays_pending(self) -> None:
        ticket, other = _ticket(6), _ticket(7)
        card = _halt_card(ticket, _attempt(other, "testing", ok=False, minutes_ago=30))
        _attempt(other, "testing", ok=True, minutes_ago=10)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_halt_card_anchored_on_a_task_is_not_read_as_a_same_numbered_attempt_of_another_lane(self) -> None:
        ticket = _ticket(17)
        coding = _attempt(ticket, "coding", ok=False, minutes_ago=30)
        card = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=coding.pk, problem="it stopped again")
        _attempt(ticket, "coding", ok=True, minutes_ago=10)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_cancel_card_is_never_withdrawn_by_a_later_success(self) -> None:
        ticket = _ticket(8)
        cancelled = _attempt(ticket, "testing", ok=False, minutes_ago=30)
        card = asks.record_ask(ticket, asks.AskKind.CANCEL, anchor_pk=cancelled.pk, problem="it was cancelled")
        _attempt(ticket, "testing", ok=True, minutes_ago=10)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_a_success_whose_outcome_is_a_failure_leaves_the_card_pending(self) -> None:
        ticket = _ticket(14)
        card = _halt_card(ticket, _attempt(ticket, "testing", ok=False, minutes_ago=30))
        refused = _attempt(ticket, "testing", ok=True, minutes_ago=10)
        TaskAttempt.objects.filter(pk=refused.pk).update(outcome=TaskAttempt.Outcome.REFUSAL)

        assert withdraw_healed([card]) == [card]
        assert _is_pending(card)

    def test_the_recovery_chain_sweep_withdraws_internal_core_stall_and_cap_cards_for_their_own_phase_only(
        self,
    ) -> None:
        ticket = _ticket(9)
        _attempt(ticket, "testing", ok=False, minutes_ago=30)
        stalled = DeferredQuestion.record("testing stalled", dedupe_marker=f"repair-stall:{ticket.pk}:testing")
        capped = DeferredQuestion.record("testing capped", dedupe_marker=f"repair-cap:{ticket.pk}:testing")
        other = DeferredQuestion.record("coding stalled", dedupe_marker=f"repair-stall:{ticket.pk}:coding")
        DeferredQuestion.objects.filter(pk__in=[stalled.pk, capped.pk, other.pk]).update(
            created_at=timezone.now() - dt.timedelta(minutes=20)
        )
        _attempt(ticket, "testing", ok=True, minutes_ago=10)

        report = drain_pending_questions()

        assert {stalled.audience, capped.audience} == {DeferredQuestion.Audience.INTERNAL}
        assert report.drained == 2
        assert not _is_pending(stalled)
        assert not _is_pending(capped)
        assert _is_pending(other)


def test_the_recovery_check_joins_core_s_heal_checks_without_replacing_them() -> None:
    assert [name for name, _check in HEAL_CHECKS] == [*_CORE_CHECKS, HALT_LANE_RECOVERED]
