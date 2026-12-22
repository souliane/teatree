import dataclasses

import pytest
from django.test import TestCase

from teatree.core.answering.question_coordinator import settle_under_grant
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.modelkit.answer_text import STOP_HERE
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, Session, Task, TaskMintRefusedError, Ticket
from teatree.core.models.blocked_step import (
    REPEAT_LIMIT,
    BlockedCause,
    BlockedStep,
    Ordered,
    Parked,
    Retry,
    ask_in_turn,
    asked_in_turn,
    blocked,
    set_aside_cards,
)
from teatree.core.models.task_handoff import RESUME_ANSWER_PREFIX
from teatree.core.question_heal import refresh_checked_facts
from tests._owner_channel import answer_on_slack, assert_a_plain_card, tap_on_slack
from tests.teatree_core._self_review_helpers import author_ticket

_TRY_AGAIN = "Try the fix once more"
_STOP = CardOption(STOP_HERE, "I start nothing more on this ticket until you say so.")
_OPTIONS = (
    CardOption(_TRY_AGAIN, "I start one more fix round with your words attached.", recommended=True),
    CardOption("Stop this ticket", "I leave the ticket stopped and start nothing more on it."),
)


def _coding_task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="coder")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)


def _step(task: Task | None, cause: BlockedCause = BlockedCause.NEEDS_DECISION, **changes: object) -> BlockedStep:
    step = BlockedStep(
        cause=cause,
        subject="the fix round that ended without a commit",
        ask="The fix round ended without a commit, so what should happen next?",
        stuck="The review still holds the change, and the fix round left the branch as it was.",
        checked=("The branch is at the same commit the review judged.",),
        options=_OPTIONS,
        task=task,
    )
    return dataclasses.replace(step, **changes)


class TestABlockedStepAsksOnceAndParksItsTicket(TestCase):
    def setUp(self) -> None:
        self.ticket = author_ticket()
        self.task = _coding_task(self.ticket)

    def test_it_raises_one_plain_card_that_says_the_chase_that_follows_without_an_answer(self) -> None:
        verdict = blocked(_step(self.task))

        assert isinstance(verdict, Parked)
        assert verdict.raised is True
        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == self.task
        text = assert_a_plain_card(card)
        assert "blocked-work list" in text
        assert "parked" not in text.casefold()

    def test_the_same_cause_and_subject_raise_no_second_card_whatever_the_wording(self) -> None:
        blocked(_step(self.task))

        again = blocked(_step(self.task, stuck="The branch did not move after the second fix round either."))

        assert isinstance(again, Parked)
        assert again.raised is False
        assert DeferredQuestion.objects.count() == 1

    def test_no_new_round_is_created_while_the_ticket_is_parked(self) -> None:
        blocked(_step(self.task))

        with pytest.raises(TaskMintRefusedError, match="waits for an admin"):
            create_phase_task(self.ticket, phase="coding", agent_id="coder", reason="Another fix round")

        assert Task.objects.filter(ticket=self.ticket).count() == 1

    def test_another_ticket_keeps_working(self) -> None:
        blocked(_step(self.task))
        other = author_ticket(issue_url="https://github.com/souliane/teatree/issues/5077")

        assert create_phase_task(other, phase="coding", agent_id="coder", reason="A fix round").ticket == other

    def test_the_answer_starts_the_next_round_with_the_answer_attached(self) -> None:
        parked = blocked(_step(self.task))
        assert isinstance(parked, Parked)

        answer_on_slack(parked.question, "Investigate why nothing was committed, then fix it")

        [resumed] = Task.objects.filter(parent_task=self.task)
        assert resumed.execution_reason.startswith(RESUME_ANSWER_PREFIX)
        assert "Investigate why nothing was committed" in resumed.execution_reason
        assert create_phase_task(self.ticket, phase="testing", agent_id="tester", reason="Test the new head")

    def test_a_decision_an_admin_already_took_on_this_ticket_is_carried_out_without_a_second_card(self) -> None:
        first = blocked(_step(self.task))
        assert isinstance(first, Parked)
        assert tap_on_slack(first.question, _TRY_AGAIN)
        next_round = _coding_task(self.ticket)

        verdict = blocked(_step(next_round, occurrence=str(next_round.pk)))

        assert verdict == Ordered(_TRY_AGAIN)
        assert not DeferredQuestion.owner_pending().exists()
        [resumed] = Task.objects.filter(parent_task=next_round)
        assert _TRY_AGAIN in resumed.execution_reason

    def test_a_stop_here_reused_on_the_same_ticket_resumes_nothing(self) -> None:
        options = (CardOption(_TRY_AGAIN, "I start one more fix round.", recommended=True), _STOP)
        first = blocked(_step(self.task, options=options))
        assert isinstance(first, Parked)
        assert tap_on_slack(first.question, STOP_HERE)
        next_round = _coding_task(self.ticket)

        verdict = blocked(_step(next_round, options=options, occurrence=str(next_round.pk)))

        assert verdict == Ordered(STOP_HERE)
        assert not Task.objects.filter(parent_task=next_round).exists()

    def test_a_stop_here_settled_under_a_grant_resumes_nothing(self) -> None:
        first = blocked(_step(self.task, options=(*_OPTIONS[:1], _STOP)))
        assert isinstance(first, Parked)

        assert settle_under_grant(first.question, STOP_HERE, action="grant", note="n", resolver_id="grant:1")

        assert not Task.objects.filter(parent_task=self.task).exists()

    def test_a_decision_taken_on_one_ticket_is_asked_again_on_another(self) -> None:
        first = blocked(_step(self.task))
        assert isinstance(first, Parked)
        assert tap_on_slack(first.question, _TRY_AGAIN)
        other_task = _coding_task(author_ticket(issue_url="https://github.com/souliane/teatree/issues/5078"))

        verdict = blocked(_step(other_task))

        assert isinstance(verdict, Parked)
        assert verdict.raised is True
        assert not Task.objects.filter(parent_task=other_task).exists()

    def test_an_answer_given_in_one_overlay_is_not_carried_out_in_another(self) -> None:
        first = blocked(_step(self.task))
        assert isinstance(first, Parked)
        assert tap_on_slack(first.question, _TRY_AGAIN)
        other = author_ticket(issue_url="https://github.com/souliane/teatree/issues/5079")
        Ticket.objects.filter(pk=other.pk).update(overlay="another")
        other.refresh_from_db()

        verdict = blocked(_step(_coding_task(other)))

        assert isinstance(verdict, Parked)
        assert verdict.raised is True


def _stored_before_facts_joined_the_key(card: DeferredQuestion) -> DeferredQuestion:
    head, _scope, occurrence = card.dedupe_marker.rsplit(":", 2)
    DeferredQuestion.objects.filter(pk=card.pk).update(dedupe_marker=f"{head}:{occurrence}")
    card.refresh_from_db()
    return card


class TestACardRaisedBeforeFactsJoinedTheKeyStaysTheCardOfItsBlock(TestCase):
    def setUp(self) -> None:
        self.task = _coding_task(author_ticket())
        first = blocked(_step(self.task))
        assert isinstance(first, Parked)
        self.card = _stored_before_facts_joined_the_key(first.question)

    def test_a_pending_card_is_not_raised_a_second_time(self) -> None:
        again = blocked(_step(self.task))

        assert again == Parked(self.card, raised=False)
        assert DeferredQuestion.objects.count() == 1
        assert set_aside_cards().get() == self.card

    def test_an_answered_card_gives_its_answer_back_and_raises_nothing(self) -> None:
        answer_on_slack(self.card, "Try once more with the log attached")

        again = blocked(_step(self.task))

        assert again == Ordered("Try once more with the log attached")
        assert DeferredQuestion.objects.count() == 1

    def test_the_cards_of_one_question_are_read_from_the_old_card_on(self) -> None:
        cards = asked_in_turn(lambda occurrence, _newest: _step(self.task, occurrence=occurrence))

        assert cards == [self.card]


class TestAMissingCapabilityShoutsOnce(TestCase):
    def _missing(self, task: Task | None = None) -> BlockedStep:
        return BlockedStep(
            cause=BlockedCause.MISSING_CAPABILITY,
            subject="the permission to read the Slack member list",
            ask="Can a Slack workspace admin give the factory the permission to read the member list?",
            stuck="The review reminder was not posted, because the reviewer cannot be named in Slack.",
            checked=("Slack refused the member list for lack of the permission users:read.",),
            links=(("the Slack app settings", "https://api.slack.com/apps"),),
            task=task,
        )

    def test_a_step_of_the_factory_itself_tells_the_admins_once_with_the_link(self) -> None:
        first = blocked(self._missing())
        second = blocked(self._missing())

        assert isinstance(first, Parked)
        assert (first.raised, second) == (True, Parked(first.question, raised=False))
        [card] = DeferredQuestion.objects.all()
        text = assert_a_plain_card(card)
        assert "https://api.slack.com/apps" in text
        shown = QuestionCard.from_row(card.evidence, card.options_json)
        assert shown is not None
        assert shown.decision is AdminDecision.CREDENTIALS

    def test_a_later_occurrence_of_the_same_facts_raises_no_second_card_while_the_first_is_open(self) -> None:
        first = blocked(dataclasses.replace(self._missing(), occurrence="2026-11-20"))
        assert isinstance(first, Parked)

        again = blocked(dataclasses.replace(self._missing(), occurrence="2026-11-21"))
        changed = blocked(dataclasses.replace(self._missing(), occurrence="2026-11-21", facts="a rotated value"))

        assert again == Parked(first.question, raised=False)
        assert isinstance(changed, Parked)
        assert changed.raised is True
        assert changed.question.pk != first.question.pk
        assert DeferredQuestion.objects.count() == 2

    def test_an_answered_block_is_not_asked_again_but_its_next_occurrence_is(self) -> None:
        first = blocked(dataclasses.replace(self._missing(), occurrence="2026-11-20"))
        assert isinstance(first, Parked)
        answer_on_slack(first.question, "The permission is added")

        replayed = blocked(dataclasses.replace(self._missing(), occurrence="2026-11-20"))
        next_day = blocked(dataclasses.replace(self._missing(), occurrence="2026-11-21"))

        assert replayed == Ordered("The permission is added")
        assert isinstance(next_day, Parked)
        assert next_day.raised is True
        assert DeferredQuestion.objects.count() == 2


class TestARepeatedFailureBecomesAQuestion(TestCase):
    def setUp(self) -> None:
        self.task = _coding_task(author_ticket())

    def test_below_the_limit_the_step_may_try_again_and_nothing_is_recorded(self) -> None:
        verdict = blocked(_step(self.task, BlockedCause.REPEATED_FAILURE, occurrences=REPEAT_LIMIT - 1))

        assert verdict == Retry(REPEAT_LIMIT - 1)
        assert not DeferredQuestion.objects.exists()

    def test_at_the_limit_it_asks_instead_of_trying_again(self) -> None:
        verdict = blocked(_step(self.task, BlockedCause.REPEATED_FAILURE, occurrences=REPEAT_LIMIT))

        assert isinstance(verdict, Parked)
        assert verdict.raised is True
        assert_a_plain_card(verdict.question)


class TestAnOwnerKeptAnswerBindsOnlyTheOccurrenceItWasGivenOn(TestCase):
    def test_a_dismissed_finding_does_not_settle_the_card_of_another_finding_on_the_same_ticket(self) -> None:
        ticket = author_ticket()
        task = _coding_task(ticket)
        options = (
            CardOption("Keep it closed and retry", "I queue one more fix.", recommended=True),
            CardOption("This finding is not real", "I record the finding as dismissed by you."),
        )
        step = _step(task, BlockedCause.GUARD_DECISION, options=options)
        first = blocked(dataclasses.replace(step, occurrence="finding-a"))
        assert isinstance(first, Parked)
        assert tap_on_slack(first.question, "This finding is not real")

        second = blocked(dataclasses.replace(step, occurrence="finding-b"))

        assert isinstance(second, Parked)
        assert second.raised is True
        assert second.question.is_pending

    def test_a_card_only_the_admin_may_answer_does_not_promise_a_place_on_the_list(self) -> None:
        ticket = author_ticket()
        listed = blocked(_step(_coding_task(ticket), BlockedCause.REPEATED_FAILURE))
        own_answer = blocked(_step(_coding_task(ticket), BlockedCause.MISSING_CAPABILITY, subject="the hook access"))

        def silence(verdict: object) -> str:
            assert isinstance(verdict, Parked)
            return QuestionCard.from_row(verdict.question.evidence, verdict.question.options_json).if_unanswered

        assert "blocked-work list" in silence(listed)
        assert "blocked-work list" not in silence(own_answer)
        assert "bump this card" in silence(own_answer)


class TestPendingStepRepair(TestCase):
    def test_a_repeated_step_repairs_only_its_pending_cards_checked_facts(self) -> None:
        task = _coding_task(author_ticket())

        def step_for(occurrence: str, previous: DeferredQuestion | None) -> BlockedStep:
            return dataclasses.replace(_step(task), occurrence=occurrence)

        ask_in_turn(step_for, cooldown=None, refresh_unmirrored=refresh_checked_facts)
        [card] = asked_in_turn(step_for)
        original_options, original_question = card.options_json, card.question
        assert "private_context" not in card.evidence
        DeferredQuestion.objects.filter(pk=card.pk).update(evidence={**card.evidence, "checked": ["An old check…"]})

        ask_in_turn(step_for, cooldown=None, refresh_unmirrored=refresh_checked_facts)

        [repaired] = asked_in_turn(step_for)
        assert repaired.pk == card.pk
        assert repaired.evidence["checked"] == list(_step(task).checked)
        assert (repaired.options_json, repaired.question) == (original_options, original_question)
        assert repaired.is_pending
        assert repaired.audits.filter(action="facts_refreshed").count() == 1
