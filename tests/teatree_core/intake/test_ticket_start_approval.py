"""The one start card: yes starts planning, not now asks again in a day, never ignores for good."""

import datetime as dt
import io
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.core import notify
from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.asking import ladder
from teatree.core.backend_protocols import IssueCloseReason
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.factory.report import ReportKind
from teatree.core.forge_url import LoopAnchorScheme, PlaceholderRow
from teatree.core.intake import issue_not_planned, ticket_assessment_facts, ticket_start_approval
from teatree.core.intake.ticket_repos import record_ticket_repos
from teatree.core.intake.ticket_start_approval import MARKER, Verb, sweep
from teatree.core.issue_hygiene import CloseOutcome
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import DeferredQuestion, PullRequest, Session, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.ticket_start_record import (
    StartSource,
    approve_start,
    approve_start_once,
    never_start,
    refuse_start_forever,
    start_approval,
    start_refusal,
)
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.loop.tick_budget import TICK_BUDGET_ENV, bounded_pass, pass_spent
from teatree.loop.tick_recovery import RECOVERY_STEP_SECONDS
from teatree.visibility import NOT_PLANNED_CLOSE, STEALTH_NOT_PLANNED_CLOSE
from tests._issue_forge import IssueForge
from tests._owner_channel import register_slack_person
from tests._project_audience_kit import OWNER, project_seen_by

pytestmark = pytest.mark.real_start_gate

ADMIN = "U0ADMIN"
ISSUE = "https://gitlab.com/team/repo/-/issues/{}"
MR = "https://gitlab.com/team/repo/-/merge_requests/3"
REVIEWED_MR = "https://gitlab.com/team/repo/-/merge_requests/{}"


def _ticket(url: str = ISSUE.format(1)) -> Ticket:
    return Ticket.objects.create(
        issue_url=url,
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        repos=["client"],
        short_description="Fix the login page",
    )


def _report_key(ticket: Ticket) -> str:
    return f"{ReportKind.START_CARD_NOT_RAISED}:{ticket.pk}"


def _open_reports() -> set[str]:
    rows = KnownIssue.objects.filter(kind=ReportKind.START_CARD_NOT_RAISED, resolved_at__isnull=True)
    return set(rows.values_list("fingerprint", flat=True))


def _reviewer_ticket(number: int) -> Ticket:
    return Ticket.objects.create(
        issue_url=REVIEWED_MR.format(number),
        overlay="t3-teatree",
        role=Ticket.Role.REVIEWER,
        short_description="Review the login page change",
    )


def _cards(ticket: Ticket) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER}{ticket.pk}:").order_by("pk"))


def _answer(card: DeferredQuestion, text: str) -> None:
    assert apply_bound_answer(BoundAnswer(question=card, answer=text, answered_by=ADMIN, typed_in=TypedIn.CHAT))


class _ClosingHost:
    def __init__(self) -> None:
        self.closes: list[tuple[str, object]] = []

    def close(self, *, host: object, issue_url: str, close: object) -> CloseOutcome:
        del host
        self.closes.append((issue_url, close))
        return CloseOutcome(kind="closed", issue_url=issue_url)


class TestTheStartCard(TestCase):
    def setUp(self) -> None:
        register_slack_person(ADMIN, superuser=True)
        self.forge = _ClosingHost()
        provider = SimpleNamespace(get_code_host_for_url=lambda overlay, url: object())
        self.enterContext(patch.object(issue_not_planned, "get_backend_provider", return_value=provider))
        self.enterContext(patch.object(issue_not_planned, "close_with_rationale", side_effect=self.forge.close))

    def test_a_branch_placeholder_row_stays_held_and_never_asks_to_start(self) -> None:
        placeholder, linked = _ticket(PlaceholderRow.url("factory/one-slot")), _ticket(ISSUE.format(2))

        with patch.object(ticket_start_approval, "free_start_seats", return_value=9):
            assert sweep() == 1
            assert ticket_start_approval.start_or_ask(placeholder) is None

        assert _cards(placeholder) == []
        assert _cards(linked)[0].evidence["about"]["url"] == ISSUE.format(2)
        assert start_refusal(placeholder) is not None
        assert _open_reports() == set()

    def test_the_pending_card_of_a_placeholder_row_is_withdrawn(self) -> None:
        ticket = _ticket()
        sweep()
        Ticket.objects.filter(pk=ticket.pk).update(issue_url=PlaceholderRow.url("factory/old-branch"))

        sweep()

        assert [card.is_pending for card in _cards(ticket)] == [False]

    def test_yes_records_the_answering_admin_and_starts_planning(self) -> None:
        ticket = _ticket()
        sweep()
        [card] = _cards(ticket)
        assert [option.label for option in CardOption.parse_all(card.options_json)] == [
            Verb.YES,
            Verb.NOT_NOW,
            Verb.NEVER,
            Verb.ON_HOLD,
        ]

        _answer(card, "yes, start")

        ticket.refresh_from_db()
        assert start_approval(ticket)["by"] == f"slack:{ADMIN}"
        assert ticket.acting_admin == f"slack:{ADMIN}"
        assert Task.objects.get(ticket=ticket).phase == "planning"

    def test_yes_lifts_a_wait_recorded_before_it_and_starts_planning(self) -> None:
        ticket = _ticket()
        sweep()
        ticket.record_wait("held until it is sorted", until=timezone.now() + dt.timedelta(days=16), set_by="example")

        _answer(_cards(ticket)[0], "yes, start")

        ticket.refresh_from_db()
        assert ticket.active_wait() is None
        assert Task.objects.get(ticket=ticket).phase == "planning"

    def test_a_wait_recorded_after_the_yes_still_holds_the_ticket(self) -> None:
        ticket = _ticket()
        sweep()
        later = timezone.now() + dt.timedelta(minutes=5)
        with patch("django.utils.timezone.now", return_value=later):
            ticket.record_wait("held after the answer", until=later + dt.timedelta(days=16), set_by="example")

        with self.assertLogs("teatree.core.answering.appliers", level="ERROR"):
            _answer(_cards(ticket)[0], "yes, start")

        ticket.refresh_from_db()
        assert ticket.active_wait() is not None
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_not_now_asks_again_after_a_day_and_not_before(self) -> None:
        ticket = _ticket()
        sweep()
        _answer(_cards(ticket)[0], "not now")

        sweep()
        assert len(_cards(ticket)) == 1
        [answered] = _cards(ticket)
        a_day_ago = (timezone.now() - dt.timedelta(hours=25)).isoformat()
        answered.evidence |= {ticket_start_approval.NOT_NOW_KEY: a_day_ago}
        answered.save(update_fields=["evidence"])
        sweep()

        assert [card.dedupe_marker for card in _cards(ticket)] == [f"{MARKER}{ticket.pk}:0", f"{MARKER}{ticket.pk}:1"]
        assert not Task.objects.exists()

    def test_never_ignores_closes_the_issue_once_and_is_never_asked_again(self) -> None:
        ticket = _ticket()
        sweep()
        _answer(_cards(ticket)[0], "never")
        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert never_start(ticket)["issue_closed"] == "closed"
        [(url, close)] = self.forge.closes
        assert (url, close.rationale, close.reason) == (
            ticket.issue_url,
            NOT_PLANNED_CLOSE,
            IssueCloseReason.NOT_PLANNED,
        )

    def test_in_stealth_never_closes_the_issue_saying_only_not_planned(self) -> None:
        ticket = _ticket()
        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            sweep()
            _answer(_cards(ticket)[0], "never")
            sweep()

        [(_, close)] = self.forge.closes
        assert close.rationale == STEALTH_NOT_PLANNED_CLOSE
        sweep()
        assert len(_cards(ticket)) == 1
        assert len(self.forge.closes) == 1

    def test_in_stealth_never_on_an_issue_its_person_alone_sees_closes_with_the_full_text(self) -> None:
        ticket = _ticket()
        with (
            patch.dict(os.environ, {MODE_SETTING: "personal"}),
            project_seen_by(OWNER, project="team/repo", site="https://gitlab.com"),
        ):
            sweep()
            _answer(_cards(ticket)[0], "never")
            sweep()

        [(_, close)] = self.forge.closes
        assert close.rationale == NOT_PLANNED_CLOSE
        sweep()
        assert len(_cards(ticket)) == 1
        assert len(self.forge.closes) == 1

    def test_never_fails_the_work_already_queued(self) -> None:
        ticket = _ticket()
        queued = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="planning"), phase="planning"
        )
        sweep()

        _answer(_cards(ticket)[0], "never")

        queued.refresh_from_db()
        assert queued.status == Task.Status.FAILED

    def test_never_on_a_merge_request_closes_nothing(self) -> None:
        ticket = _ticket(MR)
        sweep()
        _answer(_cards(ticket)[0], "never")
        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert self.forge.closes == []

    def test_yes_typed_with_answer_as_owner_starts_planning(self) -> None:
        ticket = _ticket()
        sweep()
        [card] = _cards(ticket)

        with (
            patch.object(notify, "resolve_owner_dm_backend", return_value=(MagicMock(), None)),
            patch.dict("os.environ", {}, clear=True),
        ):
            call_command("questions", "answer-as-owner", card.pk, "yes, start", stdout=io.StringIO())

        ticket.refresh_from_db()
        assert (start_approval(ticket) or {})["source"] == StartSource.CARD
        assert Task.objects.get(ticket=ticket).phase == "planning"

    def test_a_second_answer_changes_nothing(self) -> None:
        ticket = _ticket()
        sweep()
        card = _cards(ticket)[0]
        _answer(card, "not now")
        card.refresh_from_db()
        card.answer_text = "never"

        assert ticket_start_approval.apply_answer(card) is False
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED

    def test_a_card_still_out_for_a_ticket_started_another_way_is_withdrawn_and_the_next_card_goes_out(self) -> None:
        other = _ticket(ISSUE.format(2))
        ticket = _ticket(ISSUE.format(3))
        sweep()
        [card] = _cards(ticket)
        assert not _cards(other)

        approve_start_once(ticket, by=f"admin-slack:{ADMIN}:C0DM:1", source=StartSource.ADMIN_MESSAGE)
        sweep()

        card.refresh_from_db()
        assert (card.is_pending, card.answered_at) == (False, None)
        assert len(_cards(other)) == 1

    def test_an_unclear_reply_is_not_asked_again(self) -> None:
        ticket = _ticket()
        sweep()

        _answer(_cards(ticket)[0], "maybe after lunch")
        sweep()

        assert [card.is_pending for card in _cards(ticket)] == [False]
        assert not Task.objects.exists()

    def test_a_reply_that_only_starts_with_no_closes_nothing_and_asks_nothing_again(self) -> None:
        for index, reply in enumerate(("no rush, go ahead", "no problem", "no, wait for Monday"), start=1):
            with self.subTest(reply=reply):
                ticket = _ticket(ISSUE.format(index))
                ticket_start_approval.start_or_ask(ticket)

                _answer(_cards(ticket)[0], reply)

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.NOT_STARTED
                assert never_start(ticket) is None
                assert [card.is_pending for card in _cards(ticket)] == [False]

        assert self.forge.closes == []
        assert not Task.objects.exists()

    def test_one_card_is_out_per_free_seat_and_the_newest_ticket_is_asked_first(self) -> None:
        older, newer = _ticket(ISSUE.format(1)), _ticket(ISSUE.format(2))

        sweep()

        assert (len(_cards(older)), len(_cards(newer))) == (0, 1)

    def _started_ticket_gets_the_card(self, limit: int) -> None:
        owed = _ticket(ISSUE.format(30))
        Ticket.objects.filter(pk=owed.pk).update(state=Ticket.State.WORK_STARTED)
        newer = _ticket(ISSUE.format(40))
        with patch.object(ticket_start_approval, "resolve_intake_concurrency", return_value=limit):
            assert ticket_start_approval.start_or_ask(newer) is None
            sweep()
        assert [len(_cards(ticket)) for ticket in (owed, newer)] == [1, 0]

    @pytest.mark.usefixtures("on_the_built_in_overlay")
    def test_a_started_ticket_alone_may_take_the_card_at_a_single_seat(self) -> None:
        self._started_ticket_gets_the_card(1)

    @pytest.mark.usefixtures("on_the_built_in_overlay")
    def test_a_started_ticket_alone_may_take_the_card_at_an_uncapped_limit(self) -> None:
        self._started_ticket_gets_the_card(0)

    @pytest.mark.usefixtures("on_the_built_in_overlay")
    def test_started_work_keeps_priority_across_overlays(self) -> None:
        for limit in (1, 0):
            for direct in (True, False):
                with self.subTest(limit=limit, direct=direct), transaction.atomic():
                    owed, newer = _ticket(ISSUE.format(30)), _ticket(ISSUE.format(40))
                    Ticket.objects.filter(pk=owed.pk).update(state=Ticket.State.WORK_STARTED)
                    newer.overlay = "another-overlay"
                    newer.save(update_fields=["overlay"])

                    with patch.object(ticket_start_approval, "resolve_intake_concurrency", return_value=limit):
                        if direct:
                            assert ticket_start_approval.start_or_ask(newer) is None
                        sweep()

                    assert [len(_cards(ticket)) for ticket in (owed, newer)] == [1, 0]
                    transaction.set_rollback(True)

    @pytest.mark.usefixtures("on_the_built_in_overlay")
    def test_a_task_in_another_overlay_uses_the_same_capped_start_capacity(self) -> None:
        busy, held = _ticket(ISSUE.format(30)), _ticket(ISSUE.format(40))
        Ticket.objects.filter(pk=busy.pk).update(state=Ticket.State.WORK_STARTED, overlay="another-overlay")
        Task.objects.create(ticket=busy, session=Session.objects.create(ticket=busy), phase="planning")

        with patch.object(ticket_start_approval, "resolve_intake_concurrency", return_value=1):
            assert ticket_start_approval.start_or_ask(held) is None
            assert sweep() == 0

    def test_start_cards_go_out_one_at_a_time_however_many_seats_the_intake_budget_leaves(self) -> None:
        held = [_ticket(ISSUE.format(number)) for number in (1, 2, 3)]
        room = SimpleNamespace(intake_free_seats=lambda _name, budget: budget)

        with patch.object(ticket_start_approval, "get_all_overlays", return_value={"t3-teatree": room}):
            sweep()
            sweep()

        assert sum(len(_cards(ticket)) for ticket in held) == 1

    def test_a_start_card_waits_for_a_work_repository(self) -> None:
        for url in ("", ISSUE.format(5)):
            with self.subTest(url=url):
                ticket = _ticket(url)
                Ticket.objects.filter(pk=ticket.pk).update(repos=[])
                ticket.refresh_from_db()
                assert ticket_start_approval.start_or_ask(ticket) is None
                sweep()
                assert _cards(ticket) == []
                assert _open_reports() == set()

                record_ticket_repos(ticket, ["team/client"])
                assert sweep() == 1
                [card] = _cards(ticket)
                assert card.is_pending
                _answer(card, "not now")

    def test_the_sweep_withdraws_a_pending_card_when_its_repository_is_removed(self) -> None:
        ticket = _ticket()
        assert sweep() == 1
        Ticket.objects.filter(pk=ticket.pk).update(repos=[])
        sweep()
        assert [card.is_pending for card in _cards(ticket)] == [False]
        assert _open_reports() == set()

    def test_a_pass_that_has_spent_its_budget_asks_and_closes_nothing_until_the_next_one(self) -> None:
        held, refused = _ticket(ISSUE.format(1)), _ticket(ISSUE.format(2))
        refuse_start_forever(refused, by=f"slack:{ADMIN}")
        spent = {TICK_BUDGET_ENV: f"{time.time() - 1:.3f}"}

        with patch.dict(os.environ, spent), bounded_pass(RECOVERY_STEP_SECONDS):
            assert sweep(spent=pass_spent) == 0

        assert (_cards(held), self.forge.closes) == ([], [])

        assert sweep() == 1
        assert len(self.forge.closes) == 1

    def test_a_reviewer_ticket_the_admission_never_classed_gets_no_card_and_no_report(self) -> None:
        author, reviewer = _ticket(ISSUE.format(1)), _reviewer_ticket(7)

        with patch.object(ticket_start_approval, "free_start_seats", return_value=2):
            assert sweep() == 1

        assert (len(_cards(author)), len(_cards(reviewer))) == (1, 0)
        assert _open_reports() == set()
        assert start_refusal(reviewer) == (
            f"ticket {reviewer.pk} is a review: it has no start card and starts only when its author ticket is approved"
            " or it is classed as our own merge request or a colleague's request"
        )

    def test_a_reviewer_ticket_takes_no_seat_and_passes_the_gate_with_its_author_ticket(self) -> None:
        author = _ticket(ISSUE.format(1))
        PullRequest.objects.create(ticket=author, url=REVIEWED_MR.format(9), repo="team/repo", iid="9")
        reviewer = _reviewer_ticket(9)
        assert start_refusal(reviewer) is not None

        assert sweep() == 1

        assert (len(_cards(author)), len(_cards(reviewer))) == (1, 0)
        _answer(_cards(author)[0], "yes, start")
        assert start_refusal(reviewer) is None

    def test_a_held_ticket_says_whether_its_start_card_is_out(self) -> None:
        ticket = _ticket()
        assert start_refusal(ticket) == f"ticket {ticket.pk} is held: its start card is not raised yet"

        sweep()

        assert start_refusal(ticket) == f"ticket {ticket.pk} waits for an admin's yes on its start card"

    def test_no_card_is_raised_while_every_seat_is_taken(self) -> None:
        ticket = _ticket(ISSUE.format(1))

        with patch.object(ticket_start_approval, "free_start_seats", return_value=0):
            assert sweep() == 0

        assert _cards(ticket) == []

    def test_the_free_seats_are_read_once_per_sweep_however_many_tickets_are_held(self) -> None:
        tickets = [_ticket(ISSUE.format(number)) for number in range(1, 5)]

        with patch.object(ticket_start_approval, "free_start_seats", return_value=4) as seats:
            raised = sweep()

        assert seats.call_count == 1
        assert raised == 4
        assert [len(_cards(ticket)) for ticket in tickets] == [1, 1, 1, 1]

    def test_an_older_author_is_asked_when_newer_tickets_need_no_card_and_the_seat_read_spends_the_pass(self) -> None:
        older, not_now = _ticket(ISSUE.format(1)), _ticket(ISSUE.format(2))
        ticket_start_approval.start_or_ask(not_now)
        _answer(_cards(not_now)[0], "not now")
        reviewer = _reviewer_ticket(7)
        pass_spent = False

        def slow_seat_read() -> int:
            nonlocal pass_spent
            pass_spent = True
            return 1

        with patch.object(ticket_start_approval, "free_start_seats", side_effect=slow_seat_read):
            assert sweep(spent=lambda: pass_spent) == 1

        assert [len(_cards(ticket)) for ticket in (older, not_now, reviewer)] == [1, 1, 0]
        assert _open_reports() == set()

    def test_a_ticket_whose_check_raises_is_reported_and_the_sweep_still_asks_the_older_one(self) -> None:
        older, newer = _ticket(ISSUE.format(1)), _ticket(ISSUE.format(2))
        real_due = ticket_start_approval._due

        def due(rows: list[DeferredQuestion], ticket: Ticket, now: dt.datetime) -> bool:
            if ticket.pk == newer.pk:
                msg = "bad row"
                raise ValueError(msg)
            return real_due(rows, ticket, now)

        with patch.object(ticket_start_approval, "_due", side_effect=due):
            assert sweep() == 1

        assert (len(_cards(older)), _cards(newer)) == (1, [])
        assert _open_reports() == {_report_key(newer)}

    def test_a_seat_count_that_fails_fails_the_pass_once_and_blames_no_ticket(self) -> None:
        for number in range(1, 6):
            _ticket(ISSUE.format(number))

        with (
            patch.object(ticket_start_approval, "free_start_seats", side_effect=RuntimeError("no count")) as seats,
            pytest.raises(RuntimeError),
        ):
            sweep()

        assert seats.call_count == 1
        assert not KnownIssue.objects.filter(kind=ReportKind.START_CARD_NOT_RAISED).exists()
        with patch.object(ticket_start_approval, "free_start_seats", return_value=1):
            assert sweep() == 1

    def test_a_title_carrying_a_code_name_is_shown_in_plain_words_and_the_card_is_raised(self) -> None:
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(short_description="Send the store_id to the supplier")

        assert sweep() == 1

        [card] = _cards(ticket)
        assert card.evidence["about"]["title"] == "Send the store id to the supplier"
        assert _open_reports() == set()

    def test_a_card_that_was_not_raised_is_reported_for_its_ticket_until_that_ticket_has_a_card(self) -> None:
        older, newer = _ticket(ISSUE.format(1)), _ticket(ISSUE.format(2))

        with patch.object(ladder, "ask", side_effect=RuntimeError("the card store refused the row")):
            assert sweep() == 0

        assert _open_reports() == {_report_key(older), _report_key(newer)}

        assert sweep() == 1
        assert _open_reports() == {_report_key(older)}

    def test_an_ask_that_left_no_pending_admin_card_is_reported_undone_and_asked_again(self) -> None:
        ticket = _ticket()

        with patch.object(ladder, "card_kind", return_value=None):
            assert sweep() == 0

        assert (_open_reports(), DeferredQuestion.objects.count()) == ({_report_key(ticket)}, 0)
        assert sweep() == 1
        assert _open_reports() == set()

    def test_a_report_stays_through_every_sweep_while_its_ticket_has_no_card(self) -> None:
        ticket = _ticket()

        with patch.object(ladder, "card_kind", return_value=None):
            sweep()
            sweep()

        assert _open_reports() == {_report_key(ticket)}

    def test_a_report_stays_when_the_seat_limit_ends_a_sweep_before_its_ticket(self) -> None:
        unraised = _ticket(ISSUE.format(1))
        with patch.object(ladder, "card_kind", return_value=None):
            sweep()
        newer = _ticket(ISSUE.format(2))

        assert sweep() == 1

        assert (len(_cards(newer)), _cards(unraised)) == (1, [])
        assert _open_reports() == {_report_key(unraised)}

    def test_a_report_clears_once_its_ticket_is_approved_or_finished(self) -> None:
        approved, finished = _ticket(ISSUE.format(1)), _ticket(ISSUE.format(2))
        with patch.object(ladder, "card_kind", return_value=None):
            sweep()
        assert _open_reports() == {_report_key(approved), _report_key(finished)}

        approve_start(approved, by=f"slack:{ADMIN}", source=StartSource.CARD)
        Ticket.objects.filter(pk=finished.pk).update(state=Ticket.State.IGNORED)
        sweep()

        assert _open_reports() == set()


class TestAPersonsDismissalOfAStartCard(TestCase):
    def setUp(self) -> None:
        register_slack_person(ADMIN, superuser=True)
        self.forge = IssueForge()
        provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: self.forge)
        self.enterContext(patch.object(ticket_assessment_facts, "get_backend_provider", return_value=provider))
        self.ticket = _ticket()
        assert sweep() == 1
        [self.card] = _cards(self.ticket)
        outcome = dismiss_each(
            [self.card.pk], reason="not this one", resolver_id="coordinator", direct_owner=False, dispatched=False
        )
        assert outcome.dismissed == [self.card.pk]

    def _a_day_after_its_last_read(self) -> None:
        self.card.refresh_from_db()
        earlier = timezone.now() - dt.timedelta(hours=25)
        evidence = {**self.card.evidence, ticket_start_approval.FACTS_READ_KEY: earlier.isoformat()}
        DeferredQuestion.objects.filter(pk=self.card.pk).update(evidence=evidence, dismissed_at=earlier)

    def test_the_coordinators_dismissal_of_an_assigned_tickets_card_raises_nothing_on_the_next_sweep(self) -> None:
        assert sweep() == 0
        assert _cards(self.ticket) == [self.card]
        assert _open_reports() == set()

    def test_a_read_the_forge_did_not_answer_keeps_it_until_a_complete_read_shows_a_change(self) -> None:
        self.forge.fails = {"comments"}
        self._a_day_after_its_last_read()

        assert sweep() == 0
        assert _cards(self.ticket) == [self.card]

        self.forge.fails = set()
        self.forge.description = "The login form also rejects addresses with a plus sign."
        self._a_day_after_its_last_read()

        assert sweep() == 1
        assert len(_cards(self.ticket)) == 2


class TestADismissalHoldsWhileTheForgeCannotBeAsked(TestAPersonsDismissalOfAStartCard):
    """A day on, a read that could not ask the forge shows no change, so the dismissed card stays dismissed."""

    def _a_day_on_with(self, provider: object) -> tuple[int, list[DeferredQuestion]]:
        self.enterContext(patch.object(ticket_assessment_facts, "get_backend_provider", return_value=provider))
        self._a_day_after_its_last_read()
        return sweep(), _cards(self.ticket)

    def test_no_forge_resolving_for_the_issue_link_keeps_it(self) -> None:
        provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: None)

        assert self._a_day_on_with(provider) == (0, [self.card])

    def test_a_forge_lookup_that_raises_keeps_it(self) -> None:
        def unreachable(_overlay: object, _url: str) -> None:
            msg = "the credential store did not answer"
            raise ConnectionError(msg)

        assert self._a_day_on_with(SimpleNamespace(get_code_host_for_url=unreachable)) == (0, [self.card])

    def test_an_issue_read_answered_with_an_error_keeps_it(self) -> None:
        self.enterContext(patch.object(self.forge, "get_issue", return_value={"error": "401 Unauthorized"}))
        self._a_day_after_its_last_read()

        assert (sweep(), _cards(self.ticket)) == (0, [self.card])


class TestALoopsScheduleRowRaisesNoStartCard(TestCase):
    def setUp(self) -> None:
        register_slack_person(ADMIN, superuser=True)
        self.anchor = Ticket.objects.create(
            issue_url=LoopAnchorScheme.SCANNING_NEWS.url("t3-teatree"),
            repos=["app"],
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
        )

    def test_the_sweep_raises_no_card_for_it_and_the_loop_takes_its_own_phase(self) -> None:
        assert sweep() == 0

        assert _cards(self.anchor) == []
        task = create_phase_task(self.anchor, phase="scanning_news", agent_id="scanning-news", reason="daily scan")
        assert task.phase == "scanning_news"
        assert self.anchor.state == Ticket.State.NOT_STARTED

    def test_a_card_it_already_has_out_is_withdrawn(self) -> None:
        with patch("teatree.core.models.ticket_start_record.is_cadence_anchor_url", return_value=False):
            sweep()
        [card] = _cards(self.anchor)
        assert card.is_pending

        sweep()

        card.refresh_from_db()
        assert not card.is_pending


class TestAYesOnAForgeTicketWalksItToPlanning(TestCase):
    def test_the_yes_starts_planning(self) -> None:
        register_slack_person(ADMIN, superuser=True)
        forge = _ticket()
        sweep()

        _answer(_cards(forge)[0], "yes, start")

        forge.refresh_from_db()
        assert forge.state == Ticket.State.WORK_STARTED
        assert Task.objects.get(ticket=forge).phase == "planning"


class TestTheSeatCountHoldsNoTransaction(TransactionTestCase):
    def setUp(self) -> None:
        register_slack_person(ADMIN, superuser=True)
        self.ticket = _ticket()
        self.in_transaction: list[bool] = []

        def count_seats() -> int:
            self.in_transaction.append(connection.in_atomic_block)
            return 1

        self.enterContext(patch.object(ticket_start_approval, "free_start_seats", side_effect=count_seats))

    def test_the_sweep_counts_the_free_seats_before_it_opens_the_transaction_that_writes_the_card(self) -> None:
        assert sweep() == 1

        assert (self.in_transaction, len(_cards(self.ticket))) == ([False], 1)

    def test_a_ticket_started_one_by_one_counts_the_free_seats_before_its_card_is_written(self) -> None:
        assert ticket_start_approval.start_or_ask(self.ticket) is not None

        assert (self.in_transaction, len(_cards(self.ticket))) == ([False], 1)
