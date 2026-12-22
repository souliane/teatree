"""Reviewed tickets held past the stuck-ticket bound with a change to ship share one admin card."""

from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.factory.held_review_card import (
    CODE_THEM_AGAIN,
    SHIP_THEM,
    admin_chose_to_ship,
    ask_about_overdue_holds,
    hold_card,
)
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.question_actions import delegated_refusal
from teatree.core.models.question_subject import held_review_holds

_TITLE = "Show the basket total"


def _held(
    *,
    hours_ago: int,
    number: int = 5346,
    unshipped: str = "branch 5346-work",
    title: str = _TITLE,
    forge: str = "https://github.com/souliane/teatree/issues",
) -> Ticket:
    held_at = timezone.now() - timedelta(hours=hours_ago)
    return Ticket.objects.create(
        overlay="test",
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.SELF_REVIEWED,
        issue_url=f"{forge}/{number}",
        extra={
            "issue_title": title,
            "shipping_hold": {
                "reason": unshipped or "unverified: forge (HTTP 500)",
                "skipped": "no shippable diff",
                "held_at": held_at.isoformat(),
                "checked_at": "",
                "unshipped": unshipped,
            },
        },
    )


def _answer(question: DeferredQuestion, answer: str) -> None:
    DeferredQuestion.objects.filter(pk=question.pk).update(
        answered_at=timezone.now(), resolved_via=DeferredQuestion.ResolvedVia.SLACK, answer_text=answer
    )


def _rehold(ticket: Ticket) -> None:
    hold = {**ticket.extra["shipping_hold"], "held_at": (timezone.now() - timedelta(hours=8)).isoformat()}
    ticket.merge_extra(set_keys={"shipping_hold": hold})


@override_settings(STUCK_TICKET_IDLE_HOURS=6)
class TestOverdueHolds(TestCase):
    def test_a_hold_younger_than_the_bound_or_without_a_change_to_ship_raises_no_card(self) -> None:
        _held(hours_ago=5)
        _held(hours_ago=7, number=5347, unshipped="")
        assert ask_about_overdue_holds(timezone.now()) is None
        assert not DeferredQuestion.objects.exists()

    def test_raises_one_delegable_card_in_plain_words_that_recommends_sending_them_back_to_coding(self) -> None:
        tickets = [_held(hours_ago=7), _held(hours_ago=9, number=5347)]
        asked, card = hold_card(tickets)

        assert ask_about_overdue_holds(timezone.now()) is not None
        assert card.problems(asked) == []
        assert all(
            _TITLE in fact and "issues/" in fact and "branch 5346-work" in card.checked[0] for fact in card.checked
        )
        assert [(option.label, option.recommended) for option in card.options] == [
            (CODE_THEM_AGAIN, True),
            (SHIP_THEM, False),
        ]
        assert "can still be closed" in card.options[1].description
        [row] = DeferredQuestion.objects.all()
        assert delegated_refusal(row) is None

    def test_many_holds_still_fit_one_card(self) -> None:
        tickets = [_held(hours_ago=7, number=number) for number in range(7000, 7009)]
        asked, card = hold_card(tickets)
        assert card.problems(asked) == []
        assert card.checked[-1] == "And 6 more held tickets."

    def test_a_long_title_with_a_gitlab_link_and_a_long_branch_still_fits_and_is_asked(self) -> None:
        title = (
            "Show the basket total on the summary page when the shopper changes the requested quantity twice "
            "and the payment provider answers late"
        )
        gitlab = "https://gitlab.com/example-group/tooling/example-factory/-/issues"
        tickets = [
            _held(hours_ago=7, number=1234, title=title, forge=gitlab, unshipped=""),
            _held(
                hours_ago=7,
                number=1235,
                title=title,
                forge=gitlab,
                unshipped="branch factory/1235-feat-show-the-basket-total-on-the-summary",
            ),
            _held(hours_ago=7, number=1236, title=title, forge=gitlab, unshipped=f"branch factory/1236-{'x' * 90}"),
        ]
        DeferredQuestion.objects.all().delete()
        Ticket.objects.filter(pk=tickets[0].pk).update(
            extra={**tickets[0].extra, "shipping_hold": {**tickets[0].extra["shipping_hold"], "unshipped": "checkout"}}
        )
        tickets[0].refresh_from_db()

        asked, card = hold_card(tickets)

        assert card.problems(asked) == []
        assert all(f"{gitlab}/" in fact and "Show the basket total" in fact for fact in card.checked)
        assert ask_about_overdue_holds(timezone.now()) is not None

    def test_no_second_card_while_one_is_pending_or_after_its_holds_were_answered(self) -> None:
        _held(hours_ago=7)
        first = ask_about_overdue_holds(timezone.now())
        assert first is not None
        _held(hours_ago=7, number=5347)
        assert ask_about_overdue_holds(timezone.now()) is None

        _answer(first, CODE_THEM_AGAIN)
        second = ask_about_overdue_holds(timezone.now())

        assert second is not None
        assert [pair["pk"] for pair in held_review_holds(second)] == [
            Ticket.objects.get(extra__issue_title=_TITLE, issue_url__endswith="5347").pk
        ]

    def test_ship_them_is_read_back_for_the_holds_it_named_only(self) -> None:
        ticket = _held(hours_ago=7)
        question = ask_about_overdue_holds(timezone.now())
        assert question is not None
        other = _held(hours_ago=7, number=5347)

        _answer(question, SHIP_THEM)

        assert admin_chose_to_ship(ticket) is True
        assert admin_chose_to_ship(other) is False

    def test_an_answer_for_an_earlier_hold_never_ships_a_later_hold_of_the_same_ticket(self) -> None:
        ticket = _held(hours_ago=9)
        question = ask_about_overdue_holds(timezone.now())
        assert question is not None
        _answer(question, SHIP_THEM)

        _rehold(ticket)

        assert admin_chose_to_ship(ticket) is False
        assert ask_about_overdue_holds(timezone.now()) is not None

    def test_a_ship_it_on_a_per_ticket_card_of_the_hold_ships_nothing(self) -> None:
        ticket = _held(hours_ago=7)
        old = DeferredQuestion.objects.create(
            question="Should I open the merge request for this reviewed ticket that is still held?",
            dedupe_marker=f"held-review:{ticket.pk}:{ticket.extra['shipping_hold']['held_at']}",
        )
        _answer(old, "Ship it")

        assert admin_chose_to_ship(ticket) is False

    def test_a_delegate_answering_ship_them_ships_and_the_hold_is_not_asked_again(self) -> None:
        ticket = _held(hours_ago=7)
        question = ask_about_overdue_holds(timezone.now())
        assert question is not None
        DeferredQuestion.objects.filter(pk=question.pk).update(
            answered_at=timezone.now(), resolved_via=DeferredQuestion.ResolvedVia.AGENT, answer_text=SHIP_THEM
        )

        assert admin_chose_to_ship(ticket) is True
        assert ask_about_overdue_holds(timezone.now()) is None
