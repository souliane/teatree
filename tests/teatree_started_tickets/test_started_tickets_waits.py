"""A started ticket the sweep finds nothing to schedule for carries a recorded wait the check reads as its reason."""

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.started_tickets import waits
from teatree.started_tickets.admin_answer import chosen_option
from teatree.started_tickets.report import idle_summary
from teatree.started_tickets.verdict import Context, Kind, classify
from tests._owner_grant_kit import CARD
from tests._published_e2e_requests import published_e2e_requests
from tests.teatree_core.test_e2e_bypass_honoured_at_every_call_site import VISIBLE, _finish
from tests.teatree_core.test_started_tickets_tested_branch import _open, _quiet_for_hours, _tasks, _tested
from tests.teatree_started_tickets.test_started_tickets import _outcome_of, _started

pytestmark = pytest.mark.usefixtures(published_e2e_requests.__name__)


def _ran_nothing_twice(ticket: Ticket) -> None:
    _finish(ticket, "e2e", {})
    _quiet_for_hours(ticket, 6)
    _outcome_of(ticket)
    _finish(ticket, "e2e", {})
    _quiet_for_hours(ticket, 6)


def _lapse_the_wait(ticket: Ticket, *, minutes_ago: float) -> None:
    ticket.refresh_from_db()
    wait = dict(ticket.extra["recorded_wait"])
    deadline = timezone.now() - dt.timedelta(minutes=minutes_ago)
    wait["until"] = deadline.isoformat()
    Ticket.objects.filter(pk=ticket.pk).update(
        extra={**ticket.extra, "recorded_wait": wait}, recorded_wait_deadline=deadline
    )
    ticket.refresh_from_db()


class TestATestedTicketWithNothingToScheduleRecordsItsReason(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    @pytest.mark.usefixtures("factory_scene")
    def test_one_sweep_records_why_nothing_follows_the_completed_e2e_and_the_check_reads_it(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _ran_nothing_twice(ticket)
        assert ticket.issue_url in idle_summary().tickets

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        wait = ticket.active_wait()
        last_e2e = _tasks(ticket, "e2e")[-1]
        assert outcome.action.startswith("none: no review minted"), outcome.action
        assert _open(ticket) == []
        assert wait is not None
        assert wait["set_by"] == waits.SWEEP_SET_BY
        assert f"e2e task {last_e2e.pk}" in wait["reason"]
        assert f"head {forge.head[:12]}" in wait["reason"]
        summary = idle_summary()
        assert ticket.issue_url not in summary.tickets
        assert not summary.alarming

    @pytest.mark.usefixtures("factory_scene")
    def test_the_sweep_wait_is_not_a_wait_on_a_person_so_the_ticket_keeps_its_intake_seat(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _ran_nothing_twice(ticket)
        _outcome_of(ticket)
        ticket.refresh_from_db()

        verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert verdict.kind is Kind.WAITING
        assert not verdict.on_person

    @pytest.mark.usefixtures("factory_scene")
    def test_a_lapsed_sweep_wait_is_never_recorded_again_so_the_check_keeps_reading_the_ticket(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _ran_nothing_twice(ticket)
        _outcome_of(ticket)
        _lapse_the_wait(ticket, minutes_ago=10)

        lapsed = idle_summary()
        again = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.issue_url in lapsed.tickets
        assert not lapsed.alarming
        assert "waited once already" in again.action, again.action
        assert ticket.active_wait() is None
        assert ticket.issue_url in idle_summary().tickets

    @pytest.mark.usefixtures("factory_scene")
    def test_a_task_created_since_the_lapsed_wait_lets_the_sweep_record_one_more(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _ran_nothing_twice(ticket)
        _outcome_of(ticket)
        _lapse_the_wait(ticket, minutes_ago=10)
        _finish(ticket, "e2e", {})
        _quiet_for_hours(ticket, 6)

        again = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "waited once already" not in again.action, again.action
        assert ticket.active_wait() is not None

    @pytest.mark.usefixtures("factory_scene")
    def test_a_lapsed_wait_another_setter_recorded_is_not_the_sweeps_once(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _ran_nothing_twice(ticket)
        ticket.record_wait("the customer answers", until=timezone.now() - dt.timedelta(minutes=10), set_by="slack:U0A")

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "waited once already" not in outcome.action, outcome.action
        wait = ticket.active_wait()
        assert wait is not None
        assert wait["set_by"] == waits.SWEEP_SET_BY

    @pytest.mark.usefixtures("factory_scene")
    def test_a_claim_refusal_is_retried_next_pass_and_records_no_wait(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _ran_nothing_twice(ticket)

        with patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value="the worker quiesces"):
            outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("none: claims are not admitted"), outcome.action
        assert ticket.active_wait() is None
        assert ticket.issue_url in idle_summary().tickets

    def test_a_ticket_still_owed_a_task_gets_the_task_and_no_wait(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout")

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("scheduled reviewing task")
        assert ticket.active_wait() is None


def _waiting_on_a_card(number: int) -> tuple[Ticket, DeferredQuestion]:
    ticket = _started(number)
    card = DeferredQuestion.record("Which rollout?", dedupe_marker=f"test-wait-card:{number}", card=CARD)
    ticket.record_wait(f"waiting for card #{card.pk}", until=timezone.now() + dt.timedelta(days=1), set_by="slack:U0A")
    return ticket, card


_ORDER_OPTIONS = (
    CardOption("Review defers e2e rows to the e2e run", "The review stops failing e2e rows.", recommended=True),
    CardOption("Open the merge request before review", "A draft merge request opens first."),
    CardOption("Leave the order as it is", "Tickets keep bouncing."),
)
_FACTORY_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/issues/788"


def _waiting_on_an_issue_and_an_order_card(number: int, answer: str) -> tuple[Ticket, MagicMock]:
    """The shape of a triage-recorded wait: a factory issue named by its short project name, and an agent's card."""
    ticket = _started(number, state=Ticket.State.TESTED)
    Ticket.objects.filter(pk=ticket.pk).update(issue_url=f"https://gitlab.com/example-group/tracker/-/issues/{number}")
    ticket.refresh_from_db()
    PullRequest.objects.create(
        ticket=_started(number + 1),
        url=f"{_FACTORY_ISSUE}/mr",
        repo="example-group/tooling/example-factory",
    )
    card = DeferredQuestion.record(
        "How should review and e2e be ordered?",
        dedupe_marker=f"architecture:wait-{number}",
        card=replace(CARD, options=_ORDER_OPTIONS),
    )
    ticket.record_wait(
        f"Rubric row #10 needs an e2e run. Waits for the owner's answer on example-factory#788 / question {card.pk}, "
        "then rubric-waive or restate row #10.",
        until=timezone.now() + dt.timedelta(days=7),
        set_by="00000001-0000-4000-8000-000000000001",
    )
    card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
    provider = MagicMock()
    provider.get_code_host_for_url.return_value.get_issue.return_value = {
        "state": "closed",
        "closed_at": timezone.now().isoformat(),
    }
    return ticket, provider


class TestStartedTicketsWaits:
    @pytest.mark.django_db
    def test_the_sweep_lifts_any_started_tickets_wait_once_the_card_it_names_was_answered_yes(self) -> None:
        ticket, card = _waiting_on_a_card(7901)
        assert card.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.active_wait() is None
        assert ticket.extra["recorded_wait"]["reason"] == "what it waited for is settled"

    @pytest.mark.django_db
    def test_control_the_wait_stays_while_the_card_it_names_is_unanswered(self) -> None:
        ticket, _card = _waiting_on_a_card(7902)

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.active_wait() is not None

    @pytest.mark.django_db
    def test_a_wait_lifts_once_its_issue_closed_and_its_card_was_answered_with_the_leading_words_of_an_option(
        self,
    ) -> None:
        ticket, provider = _waiting_on_an_issue_and_an_order_card(7911, "Review defers e2e")

        with patch("teatree.started_tickets.waits.get_backend_provider", return_value=provider):
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert provider.get_code_host_for_url.call_args.args[1] == _FACTORY_ISSUE
        assert ticket.active_wait() is None
        assert ticket.extra["recorded_wait"]["reason"] == "what it waited for is settled"

    @pytest.mark.django_db
    def test_a_card_marking_two_options_recommended_keeps_the_wait_when_the_second_is_picked(self) -> None:
        ticket, provider = _waiting_on_an_issue_and_an_order_card(7915, "Open the merge request")
        both = [{**option.as_dict(), "recommended": True} for option in _ORDER_OPTIONS]
        DeferredQuestion.objects.filter(dedupe_marker="architecture:wait-7915").update(options_json=json.dumps(both))

        with patch("teatree.started_tickets.waits.get_backend_provider", return_value=provider):
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.active_wait() is not None

    @pytest.mark.django_db
    def test_control_a_card_answered_with_an_option_that_keeps_it_stopped_keeps_the_wait(self) -> None:
        ticket, provider = _waiting_on_an_issue_and_an_order_card(7913, "Leave the order")

        with patch("teatree.started_tickets.waits.get_backend_provider", return_value=provider):
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.active_wait() is not None


@pytest.mark.parametrize(
    ("answer", "picked"),
    [
        ("Review defers e2e", "Review defers e2e rows to the e2e run"),
        ("open the MERGE request", "Open the merge request before review"),
        ("Leave the order as it is\nmy own words", "Leave the order as it is"),
        ("Review defers", "Review defers e2e rows to the e2e run"),
        ("Review defers e2e rows to the e2e run, please", None),
        ("Revi", None),
        ("", None),
    ],
)
def test_an_answer_picks_the_option_it_names_or_the_one_whose_label_begins_with_its_words(
    answer: str, picked: str | None
) -> None:
    options = (*_ORDER_OPTIONS, CardOption("Leave it for later", "Nothing moves."))
    row = DeferredQuestion(answer_text=answer, options_json=json.dumps([option.as_dict() for option in options]))

    chosen = chosen_option(row)

    assert (chosen.label if chosen else None) == picked
    row.answer_text = "Leave"
    assert chosen_option(row) is None
