"""The factory's own repair work never raises a start card: it starts on the factory's own path."""

from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.intake import ticket_assessment, ticket_start_approval
from teatree.core.intake.ticket_start_approval import MARKER, sweep
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.ticket_start_record import (
    SELF_REPAIR_SOURCE,
    SelfRepair,
    StartSource,
    never_start,
    start_approval,
    start_refusal,
)
from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict
from teatree.deployment_mode import OFF, SELF_IMPROVE_ACT_SETTING
from teatree.ops.models.owner_ask_dispatch import ASK_ROW_KIND
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._expedite_kit import admin_expedite
from tests._owner_ask_kit import filed_ask, raised_obligation, register_owner, switch_loop
from tests.test_deployment_mode import deployed

pytestmark = pytest.mark.real_start_gate


def _row(ask_pk: int) -> Ticket:
    return Ticket.objects.create(
        issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{ASK_ROW_KIND}={ask_pk}",
        overlay=FACTORY_OVERLAY,
        role=Ticket.Role.AUTHOR,
        repos=["app"],
        short_description=f"owner ask {ask_pk}: reviewing task 290 of ticket 89 failed (recording_refused)",
    )


def _checked_as(verdict: str, *, confirmed: bool = True) -> AbstractContextManager[Any]:
    """The check before asking reads no forge and answers *verdict* at once."""

    def answered(ticket: Ticket, *, key: str, facts: object) -> None:
        proof = tuple(ticket.repos or ()) if verdict == "ALREADY_DONE" else None
        record_verdict(
            ticket,
            WantedVerdict(
                verdict=verdict,
                still_needed="no",
                reason="the gap is closed",
                key=key,
                confirmed=confirmed,
                proof_repositories=proof,
            ),
        )

    return patch.object(ticket_assessment, "_dispatch", answered)


def _start_cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER).order_by("pk"))


def _started_as_a_repair(row: Ticket) -> bool:
    row.refresh_from_db()
    approval = start_approval(row)
    return approval is not None and approval["source"] == str(StartSource.SELF_REPAIR) and start_refusal(row) is None


class TestAnObligationTheFactorysLoopsRaisedIsItsOwnRepair(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)

    def test_a_duty_finding_about_a_failed_task_starts_as_a_repair_with_no_start_card(self) -> None:
        row = _row(raised_obligation("reviewing task 290 of ticket 89 failed", origin="duty").pk)

        assert sweep() == 0

        assert _start_cards() == []
        assert _started_as_a_repair(row)

    def test_a_scanner_finding_starts_as_a_repair_with_no_start_card(self) -> None:
        row = _row(raised_obligation(origin="scanner").pk)

        sweep()

        assert _start_cards() == []
        assert _started_as_a_repair(row)

    def test_a_start_card_already_out_for_a_duty_finding_is_withdrawn(self) -> None:
        row = _row(raised_obligation(origin="duty").pk)
        with patch.object(SelfRepair, "filed", return_value=False):
            sweep()
        [card] = _start_cards()

        sweep()

        card.refresh_from_db()
        assert card.dismissed_at is not None
        assert card.answered_at is None
        assert _started_as_a_repair(row)

    def test_two_findings_of_its_loops_both_start_with_no_card_for_the_ask_ledger_paces_their_workers(self) -> None:
        first = _row(raised_obligation(origin="duty").pk)
        second = _row(raised_obligation(origin="duty").pk)

        sweep()

        assert _start_cards() == []
        assert _started_as_a_repair(first)
        assert _started_as_a_repair(second)

    def test_an_open_monitor_repair_does_not_hold_back_a_finding_of_its_loops(self) -> None:
        Ticket.objects.create(
            overlay=FACTORY_OVERLAY,
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
            extra={
                "source": SELF_REPAIR_SOURCE,
                "start_approval": {"by": "the factory", "source": str(StartSource.SELF_REPAIR)},
            },
        )
        row = _row(raised_obligation(origin="duty").pk)

        sweep()

        assert _started_as_a_repair(row)

    def test_where_acting_is_off_a_finding_of_its_loops_is_only_recorded_neither_started_nor_asked(self) -> None:
        rows = [_row(raised_obligation(origin=origin).pk) for origin in ("duty", "scanner")]

        with deployed({SELF_IMPROVE_ACT_SETTING: OFF}):
            assert sweep() == 0

            assert _start_cards() == []
            for row in rows:
                row.refresh_from_db()
                assert start_approval(row) is None
                assert "keeps the factory off its own findings" in (start_refusal(row) or "")

    def test_a_persons_dismissal_of_its_start_card_stands_and_the_next_sweep_starts_nothing(self) -> None:
        row = _row(raised_obligation(origin="duty").pk)
        with patch.object(SelfRepair, "filed", return_value=False):
            sweep()
        [card] = _start_cards()
        outcome = dismiss_each(
            [card.pk], reason="the owner dismissed it", resolver_id="coordinator", direct_owner=True, dispatched=False
        )
        assert outcome.dismissed == [card.pk]

        sweep()

        row.refresh_from_db()
        assert start_approval(row) is None
        assert [(found.pk, found.is_pending) for found in _start_cards()] == [(card.pk, False)]


class TestWorkThatIsNotTheFactorysOwnRepairStillAsks(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)

    def test_a_peer_agents_obligation_still_asks_for_its_start(self) -> None:
        row = _row(raised_obligation(origin="peer").pk)

        assert sweep() == 1

        [card] = _start_cards()
        assert card.evidence[ticket_start_approval.TICKET_KEY] == row.pk
        assert start_approval(row) is None

    def test_an_ask_the_admin_raised_starts_as_his_own_and_not_as_a_repair(self) -> None:
        row = _row(filed_ask().pk)

        assert sweep() == 0

        assert _start_cards() == []
        assert start_refusal(row) is None
        assert start_approval(row) is None


class TestAFollowUpTheFactoryRecordedForItselfThatItsCheckFoundNotNeededIsSettledWithNoCard(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)

    def test_a_peer_follow_up_found_already_done_or_superseded_is_never_started_and_asks_nobody(self) -> None:
        for verdict in ("ALREADY_DONE", "SUPERSEDED"):
            with self.subTest(verdict=verdict):
                row = _row(raised_obligation(origin="peer").pk)

                with _checked_as(verdict):
                    sweep()

                row.refresh_from_db()
                assert _start_cards() == []
                assert (never_start(row) is not None, start_approval(row)) == (True, None)

    def test_a_peer_follow_up_whose_done_claim_no_forge_fact_confirms_still_asks(self) -> None:
        row = _row(raised_obligation(origin="peer").pk)

        with _checked_as("ALREADY_DONE", confirmed=False):
            assert sweep() == 1

        assert never_start(row) is None

    def test_an_expedited_peer_follow_up_its_check_found_already_done_still_asks(self) -> None:
        row = _row(raised_obligation(origin="peer").pk)
        admin_expedite(row)

        with _checked_as("ALREADY_DONE"):
            assert sweep() == 1

        assert never_start(row) is None

    def test_a_peer_follow_up_its_check_found_waiting_still_asks(self) -> None:
        row = _row(raised_obligation(origin="peer").pk)

        with _checked_as("WAIT_FOR"):
            assert sweep() == 1

        assert never_start(row) is None

    def test_an_issue_ticket_its_check_found_already_done_still_asks(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/example-group/example-product/-/issues/5",
            overlay=FACTORY_OVERLAY,
            role=Ticket.Role.AUTHOR,
            repos=["app"],
            short_description="the widget rollout plan",
        )

        with _checked_as("ALREADY_DONE"):
            assert sweep() == 1

        assert never_start(ticket) is None
