"""The box driver: the followup loop runs the ledger's tick and publishes its snapshot; an unfiled message mints no ticket."""

import datetime as dt
import json
import time

from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.intake.ticket_start_approval import sweep as start_card_sweep
from teatree.core.models import DeferredQuestion, Ticket
from teatree.ops.models.owner_ask_dispatch import DispatchOutcome, OwnerAskDispatch
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.owner_asks import snapshot
from teatree.owner_asks.filing import filing_started_at
from teatree.owner_asks.scanner import OwnerAskLoopScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.followup_jobs import factory_followup_scanners
from teatree.types import START_TICKET_CARD
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase, filed_ask, owner_dm, register_owner, switch_loop, tick

SENTINEL = "quokka-lantern-zanzibar"


def the_loop_scanner() -> OwnerAskLoopScanner:
    [scanner] = [
        s
        for s in factory_followup_scanners(OverlayBackends(name=FACTORY_OVERLAY))
        if isinstance(s, OwnerAskLoopScanner)
    ]
    return scanner


def direct_message(ts: str) -> OwnerAskMessage:
    owner_dm(ts, text=f"please {SENTINEL} the {ts} dashboard")
    return OwnerAskMessage.objects.get(durable_key=f"slack:{FACTORY_OVERLAY}:{ts}")


class TestTheFollowupLoopRunsTheLedgerTick(TestCase):
    def setUp(self) -> None:
        register_owner()
        snapshot.path().unlink(missing_ok=True)

    def test_a_pass_with_the_loop_switched_off_starts_nothing_and_writes_no_snapshot(self) -> None:
        switch_loop(on=False)
        filed_ask()

        assert the_loop_scanner().scan() == []

        assert not OwnerAskDispatch.objects.exists()
        assert not snapshot.path().exists()

    def test_a_pass_with_the_loop_on_starts_the_worker_publishes_a_fresh_snapshot_and_names_what_it_did(self) -> None:
        switch_loop(on=True)
        ask = filed_ask()

        [signal] = the_loop_scanner().scan()

        assert signal.kind == "factory_followup.owner_ask_tick"
        assert signal.payload["dispatched"] == [ask.pk]
        assert OwnerAskDispatch.objects.get(ask=ask).outcome == DispatchOutcome.RUNNING
        published = json.loads(snapshot.path().read_text())
        assert time.time() - published["written_at"] < 60
        assert [row["id"] for row in published["asks"]] == [ask.pk]

    def test_an_enabled_pass_that_finds_nothing_to_do_publishes_and_stays_quiet(self) -> None:
        switch_loop(on=True)

        assert the_loop_scanner().scan() == []

        assert snapshot.path().exists()


class TestTheFollowupLoopFilesMessagesWhileTheAskLoopIsOff(OwnerWithTheLoopOnTestCase):
    def test_one_pass_starts_filers_and_publishes_the_filing_only_snapshot(self) -> None:
        switch_loop(on=False)
        snapshot.path().unlink(missing_ok=True)
        started = filing_started_at()
        assert started is not None
        old = direct_message("1795700001.000100")
        OwnerAskMessage.objects.filter(pk=old.pk).update(captured_at=started - dt.timedelta(days=1))
        fresh = direct_message(f"{time.time():.6f}")

        [signal] = the_loop_scanner().scan()

        assert signal.kind == "factory_followup.owner_ask_tick"
        assert (signal.payload["bound"], signal.payload["filing"]) == ([], [old.pk, fresh.pk])
        assert OwnerAskMessage.objects.get(pk=old.pk).disposition == Disposition.UNFILED
        assert not OwnerAskDispatch.objects.exists()
        published = json.loads(snapshot.path().read_text())
        assert {row["id"] for row in published["unfiled"]} == {old.pk, fresh.pk}


class TestAnUnfiledSlackMessageMintsNoTicket(OwnerWithTheLoopOnTestCase):
    def test_a_live_direct_message_gets_no_loop_ticket_and_no_start_card(self) -> None:
        message = direct_message(f"{time.time():.6f}")

        tick()
        start_card_sweep()

        assert not Ticket.objects.filter(issue_url__contains="#owner-message=").exists()
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=START_TICKET_CARD).exists()
        assert OwnerAskMessage.objects.get(pk=message.pk).disposition == Disposition.UNFILED
