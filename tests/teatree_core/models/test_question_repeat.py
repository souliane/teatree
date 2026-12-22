"""A repeated owner card is settled when it is recorded, whichever producer records it."""

import dataclasses
import datetime as dt

from django.test import TestCase

from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.modelkit.owner_decision import DIFFERS_PREFIX, AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from tests._owner_channel import owner_card
from tests.factories import planned_ticket

QUESTION = "Should we adopt the new dependency?"


def _ask(ticket: Ticket, marker: str, card: QuestionCard | None = None, **kwargs: object) -> DeferredQuestion:
    return DeferredQuestion.record(
        QUESTION,
        card=card or owner_card(AdminDecision.ARCHITECTURE),
        composed=True,
        task_session=Session.objects.create(ticket=ticket),
        dedupe_marker=marker,
        **kwargs,
    )


def _answered(ticket: Ticket, marker: str, card: QuestionCard | None = None, answer: str = "Yes") -> DeferredQuestion:
    basis = _ask(ticket, marker, card)
    assert basis.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    return basis


class TestARepeatTheOwnerAnsweredIsSettledAtRecord(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def test_another_producer_on_the_same_ticket_gets_the_owners_earlier_answer(self) -> None:
        basis = _answered(self.ticket, "first-producer:1")

        repeat = _ask(self.ticket, "second-producer:7")

        repeat.refresh_from_db()
        assert repeat.pk != basis.pk
        assert repeat.answer_text == "Yes"
        assert repeat.resolved_via == DeferredQuestion.ResolvedVia.AGENT
        audit = repeat.audits.get(resolver_id=f"fingerprint:{basis.pk}")
        assert str(basis.pk) in audit.note
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_parked_task_resumes_with_that_answer(self) -> None:
        _answered(self.ticket, "first-producer:1")
        task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="coding"
        )

        repeat = _ask(self.ticket, "second-producer:1", parked_task=task)

        repeat.refresh_from_db()
        assert repeat.status == DeferredQuestion.STATUS_ANSWERED
        assert task.child_tasks.get().execution_reason.startswith("The user answered your earlier question: Yes")

    def test_an_answer_on_another_ticket_is_not_reused_at_record(self) -> None:
        _answered(planned_ticket(), "first-producer:1")

        repeat = _ask(self.ticket, "second-producer:1")

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_an_agent_answer_is_no_basis(self) -> None:
        basis = _ask(self.ticket, "first-producer:1")
        assert basis.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.AGENT)

        repeat = _ask(self.ticket, "second-producer:1")

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending


class TestARepeatThatIsNotTheSameDecisionIsAsked(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def test_a_why_that_says_what_differs_is_asked(self) -> None:
        _answered(self.ticket, "first-producer:1")
        card = dataclasses.replace(
            owner_card(AdminDecision.ARCHITECTURE), why=f"{DIFFERS_PREFIX} the package changed its licence."
        )

        repeat = _ask(self.ticket, "second-producer:1", card)

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_another_subject_options_or_checked_facts_are_asked(self) -> None:
        _answered(self.ticket, "first-producer:1")
        variants = {
            "subject": dataclasses.replace(owner_card(AdminDecision.ARCHITECTURE), subject="Payment processing"),
            "options": dataclasses.replace(
                owner_card(AdminDecision.ARCHITECTURE),
                options=(CardOption("Adopt", "I add it.", recommended=True), CardOption("Skip", "I do not.")),
            ),
            "checked": dataclasses.replace(
                owner_card(AdminDecision.ARCHITECTURE), checked=("The package is no longer maintained.",)
            ),
        }
        for index, (name, card) in enumerate(variants.items(), start=2):
            with self.subTest(changed=name):
                repeat = _ask(self.ticket, f"second-producer:{index}", card)

                assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_a_new_round_of_a_ticketless_producer_is_asked_again(self) -> None:
        first = DeferredQuestion.record(
            QUESTION, card=owner_card(AdminDecision.ARCHITECTURE), composed=True, dedupe_marker="rounds:4:check:1"
        )
        assert first.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        second = DeferredQuestion.record(
            QUESTION, card=owner_card(AdminDecision.ARCHITECTURE), composed=True, dedupe_marker="rounds:4:check:2"
        )

        assert DeferredQuestion.objects.get(pk=second.pk).is_pending


class TestTheOwnersOwnLimitsAreNeverAnsweredFromARepeat(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def test_a_kept_decision_stays_pending(self) -> None:
        for kind in (
            AdminDecision.CREDENTIALS,
            AdminDecision.MONEY_OR_PLAN,
            AdminDecision.PUBLIC_POST,
            AdminDecision.IRREVERSIBLE,
        ):
            with self.subTest(kind=kind):
                _answered(self.ticket, f"first-producer:{kind}", owner_card(kind))

                repeat = _ask(self.ticket, f"second-producer:{kind}", owner_card(kind))

                assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending
                assert not repeat.audits.filter(resolver_id__startswith="fingerprint:").exists()

    def test_a_kept_decision_the_owner_dismissed_is_asked_again(self) -> None:
        card = owner_card(AdminDecision.IRREVERSIBLE)
        dismissed = _ask(self.ticket, "first-producer:1", card)
        dismiss_each([dismissed.pk], reason="not now", resolver_id="local", direct_owner=True, dispatched=False)

        repeat = _ask(self.ticket, "second-producer:1", card)

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_an_action_card_returns_its_own_row_and_is_not_answered_from_the_repeat(self) -> None:
        action = ActionRequest(kind=OwnerActionKind.VOID, target="17", binding="digest")
        card = dataclasses.replace(owner_card(AdminDecision.ARCHITECTURE), action=action)
        first = _answered(self.ticket, action_marker(action), card)

        repeat = _ask(self.ticket, action_marker(action), card)

        assert repeat.pk == first.pk
        assert not DeferredQuestion.objects.filter(audits__resolver_id__startswith="fingerprint:").exists()


class TestARepeatTheOwnerDismissedStaysDismissed(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def test_it_is_recorded_dismissed_naming_the_earlier_row(self) -> None:
        dismissed = _ask(self.ticket, "first-producer:1")
        dismiss_each(
            [dismissed.pk], reason="not a question for me", resolver_id="local", direct_owner=True, dispatched=False
        )

        repeat = _ask(self.ticket, "second-producer:1")

        repeat.refresh_from_db()
        assert repeat.status == DeferredQuestion.STATUS_DISMISSED
        assert str(dismissed.pk) in repeat.dismissed_reason
        assert "not a question for me" in repeat.dismissed_reason
        assert repeat.audits.get(action="dismissed").resolver_id == f"fingerprint:{dismissed.pk}"

    def test_an_age_ceiling_retirement_does_not_suppress_it(self) -> None:
        _ask(self.ticket, "first-producer:1").mark_stale("unanswered too long", resolver_id="age_ceiling")

        repeat = _ask(self.ticket, "second-producer:1")

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_a_card_settled_because_its_subject_finished_does_not_suppress_it(self) -> None:
        _ask(self.ticket, "first-producer:1").mark_stale("the ticket is done", resolver_id="record_subject_settled")

        repeat = _ask(self.ticket, "second-producer:1")

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_a_bulk_retirement_without_an_owner_channel_does_not_suppress_it(self) -> None:
        retired = _ask(self.ticket, "first-producer:1")
        DeferredQuestion.objects.filter(pk=retired.pk).update(
            dismissed_at=retired.created_at, dismissed_reason="Automated workflow now resolves this state"
        )

        repeat = _ask(self.ticket, "second-producer:1")

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_a_third_repeat_is_still_dismissed_from_the_owners_dismissal(self) -> None:
        dismissed = _ask(self.ticket, "first-producer:1")
        dismiss_each([dismissed.pk], reason="not for me", resolver_id="local", direct_owner=True, dispatched=False)
        _ask(self.ticket, "second-producer:1")

        third = _ask(self.ticket, "third-producer:1")

        third.refresh_from_db()
        assert third.status == DeferredQuestion.STATUS_DISMISSED
        assert third.audits.get(action="dismissed").resolver_id == f"fingerprint:{dismissed.pk}"


_HALT_QUESTION = "What should the factory do with the started export ticket?"
_HALT_OPTIONS = (
    CardOption("investigate", "run a debugging task on the failure", recommended=True),
    CardOption("try again", "re-plan once more with your reply as input"),
    CardOption("ignore", "stop the ticket and never re-admit its issue"),
)
_SAME_FAILURE = (("ticket state", "tested"), ("phase", "reviewing"), ("failure", "d4dde03b7927 (superseded)"))


def _halt_card(at: str, *, material: tuple[tuple[str, str], ...] = _SAME_FAILURE, wording: str = "") -> QuestionCard:
    """A halt card as the started-ticket sweep words it: a time and a phrasing that change between two asks."""
    return QuestionCard(
        about=CardSubject.factory("The widget rollout plan"),
        decision=AdminDecision.ARCHITECTURE,
        checked=(f"The last step, reviewing, failed on 11 Nov at {at} UTC.", "No merge request carries the work now."),
        blocker="Only the owner can decide whether the ticket goes on.",
        why=wording or "The factory re-planned twice and stopped both times at review.",
        options=_HALT_OPTIONS,
        quoted=wording or "The factory re-planned this ticket twice in a row.",
        repeat_key="factory-ask:324:halt",
        material=material,
    )


def _halt_ask(anchor: int, card: QuestionCard) -> DeferredQuestion:
    # No parked task and no session, and a marker that names the halted attempt.
    return DeferredQuestion.record(_HALT_QUESTION, card=card, dedupe_marker=f"factory-ask:324:halt:{anchor}")


def _owner_answers(row: DeferredQuestion, answer: str) -> DeferredQuestion:
    assert row.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    row.refresh_from_db()
    return row


class TestTheSameHaltOnTheSameTicketIsNotAskedAgain(TestCase):
    def test_the_same_halt_takes_the_answer_given_before(self) -> None:
        first = _owner_answers(_halt_ask(149, _halt_card("05:50")), "investigate")

        repeat = _halt_ask(150, _halt_card("17:32", wording="Its review request was closed without merging."))

        repeat.refresh_from_db()
        assert repeat.pk != first.pk
        assert (repeat.answer_text, repeat.resolved_via) == ("investigate", DeferredQuestion.ResolvedVia.AGENT)
        audit = repeat.audits.get(resolver_id=f"fingerprint:{first.pk}")
        assert f"question {first.pk}" in audit.note
        assert "nothing material changed" in audit.note
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_free_text_reply_is_never_the_answer_applied_again(self) -> None:
        first = _owner_answers(_halt_ask(149, _halt_card("05:50")), "investigate")
        moved = (("ticket state", "tested"), ("phase", "reviewing"), ("failure", "ffff00000000 (superseded)"))
        _owner_answers(_halt_ask(150, _halt_card("17:32", material=moved)), "please read my earlier answer first")

        third = _halt_ask(9500, _halt_card("21:00"))

        third.refresh_from_db()
        assert third.answer_text == "investigate"
        assert third.audits.filter(resolver_id=f"fingerprint:{first.pk}").exists()

    def test_a_changed_failure_is_asked_with_the_earlier_answer_and_what_changed(self) -> None:
        _owner_answers(_halt_ask(149, _halt_card("05:50")), "investigate")
        moved = (("ticket state", "tested"), ("phase", "reviewing"), ("failure", "ffff00000000 (superseded)"))

        repeat = _halt_ask(150, _halt_card("17:32", material=moved))

        repeat.refresh_from_db()
        assert repeat.is_pending
        why, fact = repeat.evidence["why"], repeat.evidence["checked"][0]
        assert why.startswith(DIFFERS_PREFIX)
        assert "you answered 'investigate'" in fact
        assert why == f"{DIFFERS_PREFIX} {fact}"
        assert "since then the failure is a different one" in fact

    def test_after_two_reuses_the_owner_is_asked_with_the_count(self) -> None:
        _owner_answers(_halt_ask(1, _halt_card("05:50")), "investigate")
        for anchor in (2, 3):
            assert DeferredQuestion.objects.get(pk=_halt_ask(anchor, _halt_card("06:00")).pk).answered_at

        fourth = _halt_ask(4, _halt_card("07:00"))

        fourth.refresh_from_db()
        assert fourth.is_pending
        assert "it was applied 3 times and the ticket stopped the same way each time" in fourth.evidence["checked"][0]

    def test_an_answer_older_than_the_window_is_not_reused(self) -> None:
        first = _owner_answers(_halt_ask(149, _halt_card("05:50")), "investigate")
        DeferredQuestion.objects.filter(pk=first.pk).update(created_at=first.created_at - dt.timedelta(days=15))

        repeat = _halt_ask(150, _halt_card("17:32"))

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending

    def test_another_ticket_with_the_same_failure_is_asked(self) -> None:
        _owner_answers(_halt_ask(149, _halt_card("05:50")), "investigate")
        other = dataclasses.replace(_halt_card("17:32"), repeat_key="factory-ask:325:halt")

        repeat = DeferredQuestion.record(_HALT_QUESTION, card=other, dedupe_marker="factory-ask:325:halt:150")

        assert DeferredQuestion.objects.get(pk=repeat.pk).is_pending
