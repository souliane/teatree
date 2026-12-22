"""The owner-ask dispatcher: one worker per actionable row, stale rows re-queued once, a lost worker reopens its row."""

import datetime as dt
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from teatree.agents.dispatch_refusal import pre_harness_refusal
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import ConfigSetting, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.task_cancel_source import cancel_said_stop, cancel_source
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.ops.models import owner_ask_dispatch
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskEvent
from teatree.ops.models.owner_ask_dispatch import DispatchOutcome, OwnerAskDispatch, worker_brief
from teatree.ops.models.owner_ask_text import TITLE_CHARACTERS
from teatree.ops.models.owner_ask_values import Evidence, Obligation
from teatree.ops.models.owner_ask_vocabulary import (
    COORDINATOR_WATCH_REQUESTER,
    FAILED_TASK_DUTY_PREFIX,
    Actor,
    AskState,
    EventKind,
    RefKind,
)
from teatree.owner_asks.cards import MARKER_PREFIX
from teatree.owner_asks.dispatch import tick as dispatch_tick
from teatree.owner_asks.obligations import raise_obligation
from teatree.owner_asks.verify import read_back as read_back_of
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._owner_ask_kit import (
    OwnerWithTheLoopOnTestCase,
    ask_in,
    confirmed,
    core_agrees_on_the_owner,
    filed_ask,
    raised_obligation,
    register_owner,
    says_and_files,
    switch_loop,
    tick,
)

NOTE = Evidence(RefKind.NOTE, "step", "looked at it")
_FIXTURE_CREDENTIAL = "fixture-read-access"
MERGE_REQUEST = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/9"


def long_ago(ask: OwnerAsk, hours: int = 25) -> None:
    OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=hours))


class TestOneWorkerPerActionableRow(OwnerWithTheLoopOnTestCase):
    def test_the_worker_brief_gives_the_scrubbed_summary_and_where_to_read_the_words_and_never_the_words(self) -> None:
        words = "Retry the upload and tell me when it is done."
        ask = filed_ask(words, summary="Retry the upload with glpat-abc123def456 and report back.")

        brief = worker_brief(ask)

        assert "glpat-abc123def456" not in brief
        assert "Retry the upload with <redacted>" in brief
        assert ask.messages.get().source_ref in brief
        assert words not in brief

    def test_a_tick_starts_a_worker_for_each_open_row_a_worker_can_move_and_writes_it_into_the_row(self) -> None:
        asked, in_flight, delivered = ask_in(AskState.ASKED), ask_in(AskState.IN_FLIGHT), ask_in(AskState.DELIVERED)
        with core_agrees_on_the_owner():
            acknowledged = ask_in(AskState.ACKNOWLEDGED)
        tick()

        for ask in (asked, in_flight):
            ask.refresh_from_db()
            assert ask.task is not None
            assert (ask.task.phase, ask.task.status) == ("restating", Task.Status.PENDING)
            assert ask.worker == f"task:{ask.task_id}"
            assert f"ask:{ask.pk}" in ask.task.execution_reason
        for ask in (delivered, acknowledged):
            ask.refresh_from_db()
            assert ask.task is None

    def test_two_ticks_never_dispatch_two_workers_for_one_row(self) -> None:
        ask = ask_in(AskState.PLANNED)

        tick()
        tick()

        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1
        assert Task.objects.filter(owner_ask_dispatches__ask=ask).count() == 1
        assert ask.events.filter(kind=EventKind.DISPATCHED).count() == 1

    def test_every_worker_rides_its_own_asks_synthetic_ticket_and_the_brief_names_the_linked_ticket(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/example-group/example-product/-/issues/5")
        linked, bare = says_and_files("one thing", ticket=ticket), filed_ask()

        tick()

        linked.refresh_from_db()
        bare.refresh_from_db()
        for ask in (linked, bare):
            assert f"owner-ask={ask.pk}" in ask.task.ticket.issue_url
        assert ticket.issue_url in linked.task.execution_reason
        assert "linked to" not in bare.task.execution_reason
        assert f"asks need {linked.pk}" in linked.task.execution_reason

    def test_an_ask_whose_title_is_as_long_as_a_title_may_be_still_gets_its_worker(self) -> None:
        ask = filed_ask()
        OwnerAsk.objects.filter(pk=ask.pk).update(title="t" * TITLE_CHARACTERS)

        tick()

        ask.refresh_from_db()
        assert ask.task is not None
        assert ask.task.ticket.short_description.startswith("ttt")
        assert len(ask.task.ticket.short_description) == Ticket.SHORT_DESCRIPTION_MAX_LENGTH

    def test_an_obligation_gets_one_worker_whose_brief_names_who_raised_it_and_not_the_owner(self) -> None:
        obligation = raised_obligation("Rebase the stale review branch onto main.", origin="peer")

        row = OwnerAskDispatch.objects.enqueue(obligation)

        assert row is not None
        assert OwnerAskDispatch.objects.enqueue(obligation) is None
        brief = row.task.execution_reason
        assert "peer-bot (peer) raised this obligation:\nRebase the stale review branch onto main." in brief
        assert "The owner asked" not in brief
        assert "the owner decides" not in brief

    def test_nothing_is_dispatched_while_the_loop_is_switched_off(self) -> None:
        switch_loop(on=False)
        filed_ask()

        assert "switched off" in tick()
        assert not OwnerAskDispatch.objects.exists()

    def test_a_worker_that_dies_without_evidence_reopens_the_row_as_worker_lost(self) -> None:
        ask = filed_ask()
        tick()
        dead = OwnerAskDispatch.objects.get(ask=ask)
        Task.objects.filter(pk=dead.task_id).update(status=Task.Status.FAILED)

        tick()

        dead.refresh_from_db()
        ask.refresh_from_db()
        assert dead.outcome == DispatchOutcome.WORKER_LOST
        assert ask.events.filter(kind=EventKind.WORKER_LOST).count() == 1
        assert ask.generation == 1
        replacement = OwnerAskDispatch.objects.get(ask=ask, generation=1)
        assert replacement.task_id not in {None, dead.task_id}
        assert ask.task_id == replacement.task_id

    def test_a_worker_that_failed_on_a_deterministic_halt_is_not_replaced_however_many_ticks_follow(self) -> None:
        ask = filed_ask()
        tick()
        dead = OwnerAskDispatch.objects.get(ask=ask)
        Task.objects.filter(pk=dead.task_id).update(
            status=Task.Status.FAILED, failure_kind=FailureKind.CREDENTIAL_MISSING
        )

        tick()
        tick()

        dead.refresh_from_db()
        ask.refresh_from_db()
        assert dead.outcome == DispatchOutcome.WORKER_LOST
        assert ask.events.filter(kind=EventKind.WORKER_LOST).count() == 1
        assert ask.generation == 0
        assert list(OwnerAskDispatch.objects.filter(ask=ask).values_list("pk", flat=True)) == [dead.pk]
        assert Task.objects.filter(ticket__issue_url__endswith=f"#owner-ask={ask.pk}").count() == 1

    def test_the_workers_of_a_duty_and_a_peer_obligation_only_read_and_pass_the_dispatch_checks(self) -> None:
        duty, peer = raised_obligation(origin="duty"), raised_obligation(origin="peer")

        tick()

        for obligation in (duty, peer):
            worker = OwnerAskDispatch.objects.get(ask=obligation).task
            assert worker.phase == "restating"
            assert pre_harness_refusal(worker, phase=worker.phase) is None

    def test_an_obligation_worker_refused_for_its_plan_is_replaced_once_by_one_that_only_reads(self) -> None:
        obligation = raised_obligation(origin="duty")
        tick()
        legacy = OwnerAskDispatch.objects.get(ask=obligation)
        Task.objects.filter(pk=legacy.task_id).update(
            phase="debugging", status=Task.Status.FAILED, failure_kind=FailureKind.PLAN_MISSING
        )

        tick()
        tick()

        replacement = OwnerAskDispatch.objects.get(ask=obligation, generation=1)
        assert replacement.task.phase == "restating"
        assert OwnerAskDispatch.objects.filter(ask=obligation).count() == 2

    def test_a_worker_lost_to_a_self_clearing_failure_is_still_replaced(self) -> None:
        for kind in (FailureKind.OUTAGE, FailureKind.LEASE_EXPIRED):
            with self.subTest(kind=kind):
                ask = filed_ask(summary=f"replace after {kind}")
                tick()
                dead = OwnerAskDispatch.objects.get(ask=ask)
                Task.objects.filter(pk=dead.task_id).update(status=Task.Status.FAILED, failure_kind=kind)

                tick()

                ask.refresh_from_db()
                assert ask.generation == 1
                assert OwnerAskDispatch.objects.get(ask=ask, generation=1).task_id not in {None, dead.task_id}

    def test_a_worker_that_finishes_with_evidence_is_done_and_one_that_moved_nothing_keeps_the_stale_clock(
        self,
    ) -> None:
        finished, unmoved = filed_ask(), filed_ask()
        tick()
        long_ago(unmoved)
        for ask in (finished, unmoved):
            Task.objects.filter(owner_ask_dispatches__ask=ask).update(status=Task.Status.COMPLETED)
        finished.advance(AskState.PLANNED, NOTE, actor=Actor.AGENT)

        tick()

        assert (
            OwnerAskDispatch.objects.get(ask=finished, step=AskState.ASKED, generation=0).outcome
            == DispatchOutcome.DONE
        )
        assert (
            OwnerAskDispatch.objects.get(ask=unmoved, step=AskState.ASKED, generation=0).outcome
            == DispatchOutcome.UNCHANGED
        )
        unmoved.refresh_from_db()
        assert timezone.now() - unmoved.last_evidence_at > dt.timedelta(hours=24)


class TestAWorkerAlreadyOnTheAskIsAdoptedNotDuplicated(OwnerWithTheLoopOnTestCase):
    def _worker_that_handed_on(self, ask: OwnerAsk) -> Task:
        tick()
        ask.refresh_from_db()
        parent = ask.task
        child = Task.objects.create(
            ticket=parent.ticket,
            session=parent.session,
            phase=parent.phase,
            parent_task=parent,
            status=Task.Status.CLAIMED,
        )
        Task.objects.filter(pk=parent.pk).update(status=Task.Status.COMPLETED)
        return child

    def test_a_linked_child_task_is_adopted_once_not_duplicated(self) -> None:
        ask = filed_ask()
        child = self._worker_that_handed_on(ask)
        tasks_before = Task.objects.count()

        tick()
        tick()

        ask.refresh_from_db()
        adopting = OwnerAskDispatch.objects.get(ask=ask, generation=1)
        assert (ask.task_id, adopting.task_id, adopting.outcome) == (child.pk, child.pk, DispatchOutcome.RUNNING)
        assert Task.objects.count() == tasks_before
        assert ask.events.filter(kind=EventKind.DISPATCHED).count() == 2

    def test_the_adopted_task_ending_without_evidence_reopens_the_row_and_a_fresh_worker_follows(self) -> None:
        ask = filed_ask()
        child = self._worker_that_handed_on(ask)
        tick()
        Task.objects.filter(pk=child.pk).update(status=Task.Status.FAILED)

        tick()

        ask.refresh_from_db()
        assert OwnerAskDispatch.objects.get(ask=ask, generation=1).outcome == DispatchOutcome.WORKER_LOST
        assert OwnerAskDispatch.objects.get(ask=ask, generation=2).task_id not in {None, child.pk}

    def test_a_task_nobody_picked_up_for_a_whole_window_is_not_adopted_so_a_stalled_ask_gets_a_worker(self) -> None:
        ask = filed_ask()
        child = self._worker_that_handed_on(ask)
        Task.objects.filter(pk=child.pk).update(
            status=Task.Status.PENDING, created_at=timezone.now() - dt.timedelta(minutes=31)
        )

        tick()

        ask.refresh_from_db()
        assert ask.task_id not in {None, child.pk}
        assert OwnerAskDispatch.objects.get(ask=ask, generation=1).task_id == ask.task_id


class TestAWorkerFinishedThroughCoreLeavesTheTicketMachineAlone(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)
        self.real = Ticket.objects.create(issue_url="https://gitlab.com/example-group/example-product/-/issues/7")

    def finish(self, ask: OwnerAsk, result: dict[str, object]) -> Ticket:
        ask.refresh_from_db()
        ask.task.claim(claimed_by="loop")
        ask.task.complete_with_attempt(result=result)
        ask.record_evidence(NOTE, actor=Actor.AGENT)
        return ask.task.ticket

    def test_an_ordinary_result_moves_no_ticket_raises_no_card_and_settles_its_row(self) -> None:
        linked, in_flight = says_and_files("one thing", ticket=self.real), ask_in(AskState.IN_FLIGHT)
        tick()

        tickets = [self.finish(ask, {"summary": "done"}) for ask in (linked, in_flight)]
        tick()

        assert [Ticket.objects.get(pk=t.pk).state for t in (*tickets, self.real)] == [Ticket.State.NOT_STARTED] * 3
        assert not self.real.tasks.exists()
        assert not DeferredQuestion.objects.exists()
        for ask in (linked, in_flight):
            assert OwnerAskDispatch.objects.get(ask=ask).outcome == DispatchOutcome.DONE

    def test_a_worker_that_stops_for_the_owner_leaves_core_s_card_on_its_own_session_not_the_real_ticket(self) -> None:
        ask = says_and_files("one thing", ticket=self.real)
        tick()

        worker_ticket = self.finish(ask, {"needs_user_input": True, "user_input_reason": "Which customer?"})

        (card,) = DeferredQuestion.objects.all()
        assert card.task_session.ticket == worker_ticket
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER_PREFIX).exists()
        assert (Ticket.objects.get(pk=self.real.pk).state, self.real.tasks.exists()) == (
            Ticket.State.NOT_STARTED,
            False,
        )


class TestOverlappingTicksActOnceOnARow(OwnerWithTheLoopOnTestCase):
    def test_two_ticks_that_both_read_a_stale_ask_flag_it_once(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        long_ago(ask)
        first, second = OwnerAsk.objects.get(pk=ask.pk), OwnerAsk.objects.get(pk=ask.pk)
        now = timezone.now()

        results = [copy.requeue_as_stale(now=now, hours=24) for copy in (first, second)]

        assert [result is not None for result in results] == [True, False]
        ask.refresh_from_db()
        assert (ask.generation, ask.events.filter(kind=EventKind.STALE).count()) == (1, 1)

    def test_two_ticks_that_both_read_a_dead_worker_reopen_the_row_once(self) -> None:
        ask = filed_ask()
        tick()
        row = OwnerAskDispatch.objects.get(ask=ask)
        Task.objects.filter(pk=row.task_id).update(status=Task.Status.FAILED)
        first, second = (OwnerAskDispatch.objects.select_related("ask").get(pk=row.pk) for _ in range(2))

        results = [copy.settle() for copy in (first, second)]

        assert results == [True, False]
        ask.refresh_from_db()
        assert (ask.generation, ask.events.filter(kind=EventKind.WORKER_LOST).count()) == (1, 1)


class TestAWorkerIsStartedFromTheRowAsItIsNow(OwnerWithTheLoopOnTestCase):
    def test_a_copy_read_before_the_row_moved_is_dispatched_for_the_step_it_is_in_now(self) -> None:
        ask = ask_in(AskState.ASKED)
        stale = OwnerAsk.objects.get(pk=ask.pk)
        ask.advance(AskState.PLANNED, NOTE, actor=Actor.AGENT)

        row = OwnerAskDispatch.objects.enqueue(stale)

        assert row is not None
        assert (row.step, f"is {AskState.PLANNED}" in row.task.execution_reason) == (AskState.PLANNED, True)

    def test_a_copy_read_before_an_agent_was_linked_starts_no_second_worker(self) -> None:
        ask = filed_ask()
        stale = OwnerAsk.objects.get(pk=ask.pk)
        ask.link_agent("agent-77")

        assert OwnerAskDispatch.objects.enqueue(stale) is None
        assert not OwnerAskDispatch.objects.filter(ask=ask).exists()


class TestAnInteractiveAgentCountsAsTheWorker(OwnerWithTheLoopOnTestCase):
    def test_a_linked_agent_keeps_the_loop_from_starting_a_second_worker_until_the_row_goes_stale(self) -> None:
        ask = confirmed(filed_ask())
        call_command("asks", "link", str(ask.pk), "--agent-id", "agent-77", stdout=StringIO())

        tick()
        ask.refresh_from_db()
        assert (ask.worker, OwnerAskDispatch.objects.filter(ask=ask).count()) == ("agent:agent-77", 0)

        long_ago(ask)
        tick()
        ask.refresh_from_db()
        assert (ask.agent_id, OwnerAskDispatch.objects.filter(ask=ask).count()) == ("", 1)

    def test_an_agent_cannot_be_linked_to_a_closed_ask(self) -> None:
        with core_agrees_on_the_owner():
            closed = ask_in(AskState.ACKNOWLEDGED)

        with pytest.raises(CommandError, match="is closed"):
            call_command("asks", "link", str(closed.pk), "--agent-id", "agent-77", stdout=StringIO())


class TestAStaleRowIsRequeuedOnce(OwnerWithTheLoopOnTestCase):
    def test_a_row_without_evidence_past_the_limit_is_flagged_and_requeued_once_with_the_flag_as_its_evidence(
        self,
    ) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        long_ago(ask)

        tick()
        tick()

        flags = OwnerAskEvent.objects.filter(ask=ask, kind=EventKind.STALE)
        assert flags.count() == 1
        assert "no evidence for 24h" in flags.get().observed
        ask.refresh_from_db()
        assert ask.generation == 1
        assert timezone.now() - ask.last_evidence_at > dt.timedelta(hours=24)

    def test_a_flag_older_than_the_latest_evidence_does_not_stop_the_next_stale_window_requeueing_again(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        now = timezone.now()
        OwnerAskEvent.objects.create(
            ask=ask, kind=EventKind.STALE, actor=Actor.LOOP, created_at=now - dt.timedelta(hours=30)
        )
        OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=now - dt.timedelta(hours=26))

        tick()

        assert OwnerAskEvent.objects.filter(ask=ask, kind=EventKind.STALE).count() == 2


class TestADeliveredObligationIsClosedByTheLoopOnItsReadBack(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)
        self.artefact = Path(tempfile.mkdtemp()) / "report.md"
        self.artefact.write_text("the stale review branch is rebased\n", encoding="utf-8")

    def _delivered(self, ask: OwnerAsk) -> OwnerAsk:
        read_back = Evidence(RefKind.FILE, str(self.artefact), read_back_of(RefKind.FILE, str(self.artefact)))
        for step in (AskState.PLANNED, AskState.IN_FLIGHT, AskState.DELIVERED):
            ask.advance(step, read_back, actor=Actor.AGENT)
        return ask

    def test_a_tick_closes_a_delivered_obligation_whose_artefact_reads_back_and_leaves_the_owners_ask_to_him(
        self,
    ) -> None:
        obligation, owners = self._delivered(raised_obligation()), self._delivered(filed_ask())

        out = tick()

        obligation.refresh_from_db()
        owners.refresh_from_db()
        assert f"closed=[{obligation.pk}]" in out
        assert (obligation.state, owners.state) == (AskState.ACKNOWLEDGED, AskState.DELIVERED)
        closing = obligation.events.get(to_state=AskState.ACKNOWLEDGED)
        assert (closing.actor, closing.ref_kind, closing.ref) == (Actor.LOOP, RefKind.FILE, str(self.artefact))

    def test_an_obligation_whose_artefact_changed_since_delivery_stays_delivered(self) -> None:
        obligation = self._delivered(raised_obligation())
        self.artefact.write_text("something else\n", encoding="utf-8")

        tick()

        obligation.refresh_from_db()
        assert obligation.state == AskState.DELIVERED
        assert obligation.events.filter(kind=EventKind.VERIFY_MISMATCH).count() == 1

    def test_an_obligation_whose_artefact_cannot_be_read_stays_delivered_and_the_tick_names_it(self) -> None:
        obligation = self._delivered(raised_obligation())
        self.artefact.unlink()

        with self.assertLogs("teatree.owner_asks.verify", "WARNING") as logged:
            out = tick()

        obligation.refresh_from_db()
        assert obligation.state == AskState.DELIVERED
        assert f"closed=[{obligation.pk}]" not in out
        assert f"UNREADABLE ask:{obligation.pk} cannot read {self.artefact}" in out
        assert any(f"ask:{obligation.pk}" in line for line in logged.output)

    def test_an_obligation_whose_merge_request_answers_without_its_state_or_head_stays_delivered(self) -> None:
        token = ForgeTokenResolution(
            credential="gitlab_token",
            overlay_name=FACTORY_OVERLAY,
            state=ForgeTokenState.TOKEN,
            token=_FIXTURE_CREDENTIAL,
        )
        # The second recorded value is what an incomplete answer read back as before it was refused.
        obligations = []
        for recorded in (f"merged@{'a' * 12}", "None@"):
            obligation = raised_obligation()
            for step in (AskState.PLANNED, AskState.IN_FLIGHT, AskState.DELIVERED):
                obligation.advance(step, Evidence(RefKind.FORGE_MR, MERGE_REQUEST, recorded), actor=Actor.AGENT)
            obligations.append(obligation)

        with (
            patch("teatree.owner_asks.verify.resolve_url_token", return_value=token),
            patch("teatree.owner_asks.verify.read_merge_request", return_value={}),
            self.assertLogs("teatree.owner_asks.verify", "WARNING"),
        ):
            out = tick()

        assert "closed=[]" in out
        for obligation in obligations:
            obligation.refresh_from_db()
            assert obligation.state == AskState.DELIVERED
            assert f"UNREADABLE ask:{obligation.pk} cannot read {MERGE_REQUEST}" in out


WATCH_FINDINGS = (
    "watch:default-branch-ci:2026-11-27",
    "watch:load:2026-11-27",
    "watch:stalled-review:2026-11-27",
)


class TestTheWatchDutiesOnTheNextTick(OwnerWithTheLoopOnTestCase):
    def setUp(self) -> None:
        super().setUp()
        registry = ConfigSetting.objects.get_effective("overlays")
        registry[FACTORY_OVERLAY]["owner_asks_tick_cap"] = len(WATCH_FINDINGS)
        ConfigSetting.objects.set_value("overlays", registry)

    def _raise_watch_findings(self) -> list[OwnerAsk]:
        return [raised_obligation(f"Look into {key}.", origin="duty", key=key) for key in WATCH_FINDINGS]

    def test_old_failure_duties_are_reconciled_before_other_duties_dispatch(self) -> None:
        duties = self._raise_watch_findings()
        failures = [
            raise_obligation(
                Obligation(
                    origin="duty",
                    requester=COORDINATOR_WATCH_REQUESTER,
                    key=f"{FAILED_TASK_DUTY_PREFIX}{pk}",
                    what=text,
                )
            )
            for pk, text in enumerate(("Repair the interrupted claim.", "Check why the review failed."), start=319)
        ]

        first, second = dispatch_tick(timezone.now()), dispatch_tick(timezone.now())

        assert (sorted(first.dispatched), second.dispatched) == (sorted(duty.pk for duty in duties), [])
        assert first.closed == [ask.pk for ask in failures]
        assert Task.objects.filter(owner_ask_dispatches__ask__in=duties).count() == len(duties)
        assert not OwnerAsk.objects.open().filter(pk__in=[ask.pk for ask in failures]).exists()
        assert not Task.objects.filter(owner_ask_dispatches__ask__in=failures).exists()

    def test_a_reconciled_failure_duty_retires_queued_and_claimed_work_in_its_chain(self) -> None:
        failure = raise_obligation(
            Obligation(
                origin="duty",
                requester=COORDINATOR_WATCH_REQUESTER,
                key=f"{FAILED_TASK_DUTY_PREFIX}319",
                what="Repair the interrupted claim.",
            )
        )
        dispatch = OwnerAskDispatch.objects.enqueue(failure)
        assert dispatch is not None
        claimed = dispatch.task
        assert claimed is not None
        claimed.claim(claimed_by="worker")
        queued = Task.objects.create(
            ticket=claimed.ticket, session=claimed.session, parent_task=claimed, phase=claimed.phase
        )
        other = self._raise_watch_findings()[0]
        other_dispatch = OwnerAskDispatch.objects.enqueue(other)
        assert other_dispatch is not None
        assert other_dispatch.task is not None

        first, second = dispatch_tick(timezone.now()), dispatch_tick(timezone.now())

        dispatch.refresh_from_db()
        assert first.closed == [failure.pk]
        assert second.closed == []
        assert dispatch.outcome != DispatchOutcome.RUNNING
        for task in (claimed, queued):
            task.refresh_from_db()
            assert task.status == Task.Status.FAILED
            assert cancel_said_stop(task)
            assert cancel_source(task) == "system"
            assert task.attempts.count() == 1
        other_dispatch.task.refresh_from_db()
        assert other_dispatch.task.status == Task.Status.PENDING

    def test_a_duty_whose_worker_cannot_start_is_named_and_the_other_duties_still_get_theirs(self) -> None:
        duties = self._raise_watch_findings()
        broken = duties[2]
        real_start = owner_ask_dispatch._start_worker

        def start(ask: OwnerAsk) -> Task:
            if ask.pk == broken.pk:
                message = "no host ticket"
                raise RuntimeError(message)
            return real_start(ask)

        with patch.object(owner_ask_dispatch, "_start_worker", start):
            report = dispatch_tick(timezone.now())

        assert sorted(report.dispatched) == sorted(duty.pk for duty in duties if duty.pk != broken.pk)
        assert report.unreadable == [f"ask:{broken.pk} no worker could be started: no host ticket"]
