"""A repeat card on a subject the owner already answered is refused with their own words, never answered by code."""

import dataclasses
from datetime import timedelta

from django.db.models.signals import post_init
from django.test import TestCase

from teatree.core.answering.earlier_answers import DIFFERS_PREFIX, MAX_SHOWN_CHARS, earlier_answer_problem
from teatree.core.modelkit.owner_decision import (
    ADMIN_KEPT_DECISIONS,
    ADMIN_RAISABLE_DECISIONS,
    HELD_PR_MARKER_PREFIX,
    AdminDecision,
)
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_actions import RELEASED_MARKER_PREFIX
from tests._owner_channel import POLLER_PACE, POLLER_REPEAT, UNRELATED, answered_owner_row, owner_card
from tests.factories import planned_ticket

EARLIER = "May I use the deploy credential for this run?"
ANSWER = "Use the vault entry for this run only."
REPEAT = "Could I borrow the deploy token for the build?"
LONG_AGO = timedelta(days=40)
DESIGN_KINDS = (AdminDecision.ARCHITECTURE, AdminDecision.PRODUCT_SCOPE)


def _problem(ticket_id: int | None, card: QuestionCard, question: str, marker: str = "") -> str:
    return earlier_answer_problem(ticket_id, card, question, marker)


def _card(decision: AdminDecision = AdminDecision.CREDENTIALS, *, why: str = "The build needs it.") -> QuestionCard:
    return dataclasses.replace(owner_card(decision), why=why)


class TestARepeatCardIsRefusedWithTheOwnersWords(TestCase):
    def test_a_reworded_repeat_shows_the_earlier_question_and_answer_and_the_way_forward(self) -> None:
        ticket = planned_ticket()
        answered_owner_row(ticket, EARLIER, ANSWER)

        problem = _problem(ticket.pk, _card(), REPEAT)

        assert EARLIER in problem
        assert ANSWER in problem
        assert DIFFERS_PREFIX in problem

    def test_every_raisable_kind_is_refused_including_the_kept_ones(self) -> None:
        for kind in ADMIN_RAISABLE_DECISIONS:
            with self.subTest(kind=kind):
                ticket = planned_ticket()
                answered_owner_row(ticket, EARLIER, ANSWER, decision=kind)

                assert ANSWER in _problem(ticket.pk, _card(kind), REPEAT)

    def test_a_why_that_states_the_difference_is_not_refused(self) -> None:
        ticket = planned_ticket()
        answered_owner_row(ticket, EARLIER, ANSWER)

        why = f"  {DIFFERS_PREFIX} the build now needs a second host."

        assert _problem(ticket.pk, _card(why=why), REPEAT) == ""

    def test_only_the_three_newest_answers_are_shown(self) -> None:
        ticket = planned_ticket()
        for hours in (5, 4, 3, 2):
            answered_owner_row(ticket, f"Question {hours}?", f"Answer {hours}.", ago=timedelta(hours=hours))

        problem = _problem(ticket.pk, _card(), REPEAT)

        assert [f"Answer {hours}." in problem for hours in (2, 3, 4, 5)] == [True, True, True, False]

    def test_a_long_answer_is_shown_cut_short(self) -> None:
        ticket = planned_ticket()
        answered_owner_row(ticket, EARLIER, "x" * (MAX_SHOWN_CHARS + 50))

        problem = _problem(ticket.pk, _card(), REPEAT)

        assert "x" * MAX_SHOWN_CHARS in problem
        assert "x" * (MAX_SHOWN_CHARS + 1) not in problem


class TestWhatIsNotAnEarlierAnswer(TestCase):
    def test_a_one_time_approval_with_no_ticket_has_nothing_to_read(self) -> None:
        answered_owner_row(None, EARLIER, ANSWER)

        assert _problem(None, _card(), REPEAT) == ""

    def test_an_answer_that_is_not_the_owners_on_this_ticket_and_kind_in_the_last_day_does_not_count(self) -> None:
        cases: dict[str, dict[str, object]] = {
            "answered over a day ago": {"ago": timedelta(hours=25)},
            "answered by an agent": {"resolved_via": DeferredQuestion.ResolvedVia.AGENT},
            "an internal row": {"audience": DeferredQuestion.Audience.INTERNAL},
            "another kind": {"decision": AdminDecision.ARCHITECTURE},
            "a held-pull-request wait": {"dedupe_marker": f"{HELD_PR_MARKER_PREFIX}7"},
            "an action card": {"evidence": owner_card(AdminDecision.CREDENTIALS).to_evidence() | {"action": {}}},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                ticket = planned_ticket()
                answered_owner_row(ticket, EARLIER, ANSWER, **fields)

                assert _problem(ticket.pk, _card(), REPEAT) == ""

    def test_an_answer_on_another_ticket_does_not_count(self) -> None:
        answered_owner_row(planned_ticket(), EARLIER, ANSWER)

        assert _problem(planned_ticket().pk, _card(), REPEAT) == ""

    def test_the_same_question_asked_again_under_the_same_marker_is_left_to_the_dedupe_that_hands_the_answer_back(
        self,
    ) -> None:
        ticket = planned_ticket()
        answered_owner_row(ticket, EARLIER, ANSWER, dedupe_marker="credentials:deploy")

        assert _problem(ticket.pk, _card(), f"  {EARLIER.lower()}  ", "credentials:deploy") == ""

    def test_the_same_question_asked_again_under_another_marker_shows_the_answer_nothing_hands_back(self) -> None:
        ticket = planned_ticket()
        answered_owner_row(ticket, EARLIER, ANSWER, dedupe_marker="credentials:deploy")

        assert ANSWER in _problem(ticket.pk, _card(), EARLIER, "credentials:deploy-again")
        assert ANSWER in _problem(ticket.pk, _card(), EARLIER, "")


def _design_answer(question: str = POLLER_PACE, *, ticket: Ticket | None = None, **fields: object) -> None:
    row: dict[str, object] = {"decision": AdminDecision.ARCHITECTURE, "ago": LONG_AGO}
    answered_owner_row(ticket, question, ANSWER, **row | fields)


def _design_problem(
    question: str = POLLER_REPEAT,
    *,
    ticket: Ticket | None = None,
    marker: str = "",
    kind: AdminDecision = AdminDecision.ARCHITECTURE,
) -> str:
    return _problem(None if ticket is None else ticket.pk, _card(kind), question, marker)


class TestADesignSubjectAnAdminAnsweredIsNotAskedAgain(TestCase):
    def test_a_card_with_no_ticket_is_refused_with_an_answer_of_any_age(self) -> None:
        _design_answer()

        problem = _design_problem()

        assert POLLER_PACE in problem
        assert ANSWER in problem
        assert DIFFERS_PREFIX in problem

    def test_either_design_kind_answered_on_another_ticket_counts_for_both(self) -> None:
        for answered in DESIGN_KINDS:
            for asked in DESIGN_KINDS:
                with self.subTest(answered=answered, asked=asked):
                    DeferredQuestion.objects.all().delete()
                    _design_answer(ticket=planned_ticket(), decision=answered)

                    problem = _problem(planned_ticket().pk, _card(asked), POLLER_REPEAT)

                    assert ANSWER in problem

    def test_a_card_about_another_subject_is_raised(self) -> None:
        _design_answer()

        assert _design_problem(UNRELATED) == ""
        assert _design_problem(UNRELATED, ticket=planned_ticket()) == ""

    def test_an_older_answer_on_the_same_ticket_about_another_subject_is_not_shown(self) -> None:
        ticket = planned_ticket()
        _design_answer(ticket=ticket)

        assert _design_problem(UNRELATED, ticket=ticket) == ""

    def test_only_the_answers_that_could_share_the_subject_are_read(self) -> None:
        _design_answer(POLLER_PACE)
        _design_answer("Delete the pollers?")
        for number in range(25):
            _design_answer(f"{UNRELATED} Variant {number}.")
        read: list[str] = []

        def note(sender: object, instance: DeferredQuestion, **kwargs: object) -> None:
            read.append(instance.question)

        post_init.connect(note, sender=DeferredQuestion, weak=False)
        self.addCleanup(post_init.disconnect, note, sender=DeferredQuestion)

        assert POLLER_PACE in _design_problem()
        assert "Delete the pollers?" in _design_problem("delete  the pollers?")
        assert {POLLER_PACE, "Delete the pollers?"} <= set(read)
        assert not [question for question in read if question.startswith(UNRELATED)]

    def test_two_shared_words_do_not_make_one_subject(self) -> None:
        _design_answer()

        assert _design_problem("May the pollers drop the GitLab events table?") == ""

    def test_words_every_factory_card_uses_name_no_subject(self) -> None:
        _design_answer("Should the factory open a merge request for this ticket now?")

        assert _design_problem("Should the factory close the merge request on this ticket?") == ""

    def test_a_why_that_states_the_difference_is_not_refused(self) -> None:
        _design_answer()
        card = _card(AdminDecision.ARCHITECTURE, why=f"{DIFFERS_PREFIX} the webhooks are live now.")

        assert _problem(None, card, POLLER_REPEAT) == ""

    def test_what_no_admin_decided_does_not_count(self) -> None:
        cases: dict[str, dict[str, object]] = {
            "answered by an agent": {"resolved_via": DeferredQuestion.ResolvedVia.AGENT},
            "a policy default": {"resolved_via": DeferredQuestion.ResolvedVia.POLICY},
            "an internal row": {"audience": DeferredQuestion.Audience.INTERNAL},
            "a one-time approval": {"decision": AdminDecision.CREDENTIALS},
            "a held-pull-request wait": {"dedupe_marker": f"{HELD_PR_MARKER_PREFIX}7"},
            "a released non-decision": {"dedupe_marker": f"{RELEASED_MARKER_PREFIX}pollers"},
            "an action card": {"evidence": owner_card(AdminDecision.ARCHITECTURE).to_evidence() | {"action": {}}},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                DeferredQuestion.objects.all().delete()
                _design_answer(**fields)

                assert _design_problem() == ""

    def test_a_one_time_approval_still_reads_only_this_tickets_last_day(self) -> None:
        for kind in ADMIN_KEPT_DECISIONS:
            with self.subTest(kind=kind):
                DeferredQuestion.objects.all().delete()
                ticket = planned_ticket()
                answered_owner_row(None, POLLER_PACE, ANSWER, decision=kind)
                answered_owner_row(planned_ticket(), POLLER_PACE, ANSWER, decision=kind)
                answered_owner_row(ticket, POLLER_PACE, ANSWER, decision=kind, ago=timedelta(hours=25))

                assert _problem(ticket.pk, _card(kind), POLLER_REPEAT) == ""

    def test_the_exact_question_answered_with_no_ticket_is_shown_not_raised_again(self) -> None:
        _design_answer("Delete the pollers?")

        assert ANSWER in _design_problem("delete  the pollers?")

    def test_the_exact_question_answered_on_this_ticket_is_handed_back_only_under_its_own_marker_at_any_age(
        self,
    ) -> None:
        for kind in DESIGN_KINDS:
            with self.subTest(kind=kind):
                DeferredQuestion.objects.all().delete()
                ticket = planned_ticket()
                _design_answer(ticket=ticket, decision=kind, dedupe_marker="planning:7:pace", ago=timedelta(days=2))

                assert _design_problem(POLLER_PACE, ticket=ticket, marker="planning:7:pace", kind=kind) == ""
                assert ANSWER in _design_problem(POLLER_PACE, ticket=ticket, marker="planning:7:pace-again", kind=kind)
