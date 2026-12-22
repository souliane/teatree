"""While an escalation is open, the owner's next thread message goes to the coordinator, then routes back."""

import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents import live_mailbox
from teatree.agents.coordinator_session import turn_answer_thread
from teatree.agents.data_fence import data_rule, fenced
from teatree.agents.live_client import LiveRefusedError
from teatree.agents.live_registry import LiveSessionRegistry
from teatree.agents.owner_answer import AnswerThread
from teatree.core.answering.escalation import ESCALATION_DEADLINE, record_request
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DmContext, PendingChatInjection, Session, SessionCommand, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.thread_binding import slack_command_id
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.slack_answer import card_discussion
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loop.slack_answer.orchestration import WorkOrigin, dispatch_work
from tests._escalation_peers import AcceptingSession, live_task_of
from tests.teatree_agents._live_owner import OwnerLoop
from tests.teatree_loop.slack_answer.test_cycle import _USER_UID, RecordingBackend, _resolver

_OWNER_TEXT = "Use the second option for the backfill"


class _Thread(TestCase):
    """A bound Slack thread whose ticket has a finished answering task and a running planning task."""

    def setUp(self) -> None:
        reading = InboundReading(
            intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="build feature", source=ReadingSource.MODEL
        )
        self.coordinator = dispatch_work(
            reading=reading,
            fingerprint="bound-feature",
            origin=WorkOrigin("", "C1", "100.0", ("100.0",), "build feature"),
        )
        Task.objects.filter(pk=self.coordinator.pk).update(status=Task.Status.COMPLETED)
        self.ticket = self.coordinator.ticket
        self.asker = Task.objects.create(
            ticket=self.ticket,
            slack_origin=self.coordinator.slack_origin,
            session=Session.objects.create(ticket=self.ticket),
            phase="planning",
            status=Task.Status.CLAIMED,
        )
        self.registry = LiveSessionRegistry()
        runtime = self.enterContext(tempfile.TemporaryDirectory(prefix="t3-esc-", dir="/tmp"))
        self.broker = self.enterContext(
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(runtime), registry=lambda: self.registry)
        )
        self.enterContext(patch.object(live_mailbox, "shared_broker", return_value=self.broker))
        self.backend = RecordingBackend()
        self.client = Mock(unreachable={})
        self.client.sessions.return_value = [
            {"task": self.asker.pk, "ticket": self.ticket.pk, "state": "busy", "steerable": True}
        ]
        self.client.steer.return_value = {"outcome": "accepted_current_turn", "code": None, "accepted_at": "now"}

    def _owner_message(self, text: str = _OWNER_TEXT, ts: str = "101.0") -> PendingChatInjection:
        row = PendingChatInjection.record(
            channel="C1", slack_ts=ts, text=text, context=DmContext(user_id=_USER_UID, thread_ts="100.0")
        )
        assert row is not None
        self.backend.message_meta[ts] = {"ts": ts, "thread_ts": "100.0"}
        return row

    def _cycle(self):
        with patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=self.client):
            return run_slack_answer_cycle(messaging_resolver=_resolver(self.backend))

    def _escalate(self) -> DeferredQuestion:
        return record_request(self.asker, kind="internal", message="Which backfill order?")


class TestAnOpenEscalationRoutesToTheCoordinator(_Thread):
    def test_the_owner_message_resumes_the_coordinator_task_and_does_not_steer_the_asker(self) -> None:
        self._escalate()
        row = self._owner_message()

        report = self._cycle()

        assert report.dispatched == 1
        self.client.steer.assert_not_called()
        child = Task.objects.get(parent_task=self.coordinator)
        assert child.phase == "answering"
        assert _OWNER_TEXT in child.execution_reason
        assert fenced("OWNER MESSAGE", _OWNER_TEXT) in child.execution_reason
        assert data_rule("OWNER MESSAGE") in child.execution_reason
        row.refresh_from_db()
        assert row.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert not SessionCommand.objects.filter(task=self.asker).exists()

    def test_a_live_coordinator_session_receives_it_instead(self) -> None:
        self._escalate()
        self._owner_message()
        live_coordinator = Task.objects.create(
            ticket=self.ticket,
            slack_origin=self.coordinator.slack_origin,
            session=Session.objects.create(ticket=self.ticket),
            phase="answering",
        )
        live = live_task_of(live_coordinator)
        session = AcceptingSession()
        self.broker.register(
            room=str(self.ticket.pk), harness="claude_sdk", label=f"answering task {live.pk}", task=live
        )
        with OwnerLoop(self.registry, live, session):
            self._cycle()

        self.client.steer.assert_not_called()
        quoted_fence = "\n".join(f"> {line}" for line in fenced("OWNER MESSAGE", _OWNER_TEXT).splitlines())
        assert quoted_fence in session.delivered[0]
        assert not Task.objects.filter(parent_task__isnull=False).exists()

    def test_the_threads_live_coordinator_takes_it_as_a_turn_answered_under_the_reply(self) -> None:
        self._escalate()
        row = self._owner_message()
        live = Task.objects.create(
            ticket=self.ticket,
            slack_origin={**self.coordinator.slack_origin, "asker_level": "admin"},
            session=Session.objects.create(ticket=self.ticket),
            phase=COORDINATING_PHASE,
            status=Task.Status.CLAIMED,
        )
        self.client.sessions.return_value = [{"task": live.pk, "ticket": self.ticket.pk, "state": "idle"}]
        self.client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}

        report = self._cycle()

        command_id = slack_command_id(row.overlay, "C1", "101.0")
        assert report.dispatched == 1
        assert self.client.follow_up.call_args.kwargs["command_id"] == command_id
        assert not Task.objects.filter(parent_task__isnull=False).exists()
        assert turn_answer_thread(live, command_id, []) == AnswerThread("C1", "101.0", command_id, exact_message=True)

    def test_a_worker_refusing_to_list_its_sessions_leaves_the_reply_to_the_resumed_coordinator(self) -> None:
        self._escalate()
        self._owner_message()
        self.client.sessions.side_effect = LiveRefusedError("live.list refused", "refused")

        report = self._cycle()

        assert report.dispatched == 1
        assert Task.objects.get(parent_task=self.coordinator).phase == "answering"

    def test_the_message_reaches_the_asker_when_nobody_can_be_told(self) -> None:
        Task.objects.filter(pk=self.coordinator.pk).update(phase="planning")
        self._escalate()
        row = self._owner_message()

        self._cycle()

        self.client.steer.assert_called_once()
        row.refresh_from_db()
        assert row.answer_kind == PendingChatInjection.AnswerKind.SESSION

    def test_a_broker_that_cannot_start_leaves_the_message_to_the_resumed_coordinator_task(self) -> None:
        self._escalate()
        self._owner_message()

        with patch.object(live_mailbox, "shared_broker", side_effect=OSError("no socket")):
            report = self._cycle()

        assert report.dispatched == 1
        self.client.steer.assert_not_called()
        assert Task.objects.get(parent_task=self.coordinator).phase == "answering"

    def test_a_message_another_cycle_already_answered_is_not_routed_twice(self) -> None:
        self._escalate()
        self._owner_message()

        with patch.object(card_discussion, "_mark_unit_loop_replied", return_value=False):
            self._cycle()

        self.client.steer.assert_not_called()
        assert not Task.objects.filter(parent_task=self.coordinator).exists()

    def test_a_routing_failure_releases_the_message_for_the_next_cycle(self) -> None:
        self._escalate()
        row = self._owner_message()

        with patch.object(card_discussion, "_route_to_coordinator", side_effect=RuntimeError("boom")):
            report = self._cycle()

        assert report.errors == 1
        row.refresh_from_db()
        assert row.loop_replied_at is None

    def test_pause_still_reaches_the_task_while_a_request_is_open(self) -> None:
        self._escalate()
        self._owner_message(text="pause")
        self.client.pause.return_value = {"outcome": "accepted_current_turn", "code": None, "accepted_at": "now"}

        self._cycle()

        self.client.pause.assert_called_once()
        assert not Task.objects.filter(parent_task=self.coordinator).exists()


class TestTheMessageRoutesBack(_Thread):
    def test_once_the_request_is_answered_the_message_steers_the_asker_again(self) -> None:
        request = self._escalate()
        assert request.apply_answer("go with the second", resolved_via="agent") is not None
        self._owner_message()

        self._cycle()

        self.client.steer.assert_called_once()
        assert not Task.objects.filter(parent_task=self.coordinator).exists()

    def test_once_the_request_expired_the_message_steers_the_asker_again(self) -> None:
        request = self._escalate()
        DeferredQuestion.objects.filter(pk=request.pk).update(
            created_at=timezone.now() - ESCALATION_DEADLINE - timedelta(minutes=1)
        )
        self._owner_message()

        self._cycle()

        self.client.steer.assert_called_once()

    def test_a_request_on_another_ticket_does_not_take_this_thread(self) -> None:
        elsewhere = Ticket.objects.create(overlay="t3-teatree", issue_url="https://github.com/acme/widgets/issues/5")
        other = Task.objects.create(
            ticket=elsewhere,
            session=Session.objects.create(ticket=elsewhere),
            phase="planning",
            status=Task.Status.CLAIMED,
        )
        record_request(other, kind="internal", message="Elsewhere?")
        self._owner_message()

        self._cycle()

        self.client.steer.assert_called_once()
        assert not Task.objects.filter(parent_task=self.coordinator).exists()
