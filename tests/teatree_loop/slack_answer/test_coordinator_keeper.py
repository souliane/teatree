"""The factory has one coordinator: the keeper starts it, and every admin message from any thread reaches it."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future
from datetime import timedelta
from typing import Any, ClassVar
from unittest.mock import patch

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.agents.coordinator_audience import AUDIENCE_RULE
from teatree.agents.coordinator_session import deliver_turn_answer
from teatree.agents.live_control import LiveFence
from teatree.agents.live_idle import idle_policy_for
from teatree.agents.live_registry import shared_registry
from teatree.agents.runner_heartbeat import HeartbeatRuntime, drain_reason_closing_connection, drive_with_heartbeat
from teatree.agents.runner_interruption import CeilingSalvage
from teatree.agents.runner_outcomes import record_outcome
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.runner_usage import DispatchProvenance
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.agents.session_lineage import resume_session_id
from teatree.core.coordinator_turn import resident_coordinators
from teatree.core.managers_task_claim import process_exit
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DeferredQuestion, DmContext, IssuedSession, PendingChatInjection, Task, TaskAttempt
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.task_cancel_source import record_cancel
from teatree.loop.slack_answer.coordinator_keeper import keep_coordinators, keep_the_coordinator, quick_ends
from teatree.loop.slack_answer.coordinator_unavailable import STALL_KIND
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.utils.standing_conversation import factory_row_anchor
from teatree.utils.thread_db import close_thread_db_connections
from tests._owner_channel import OWNER_SLACK_ID, register_slack_person
from tests.teatree_agents._sdk_fake import InterruptibleSession, OneSessionHarness, assistant_text, result_message
from tests.teatree_agents.test_coordinator_session import _SESSION, _AnsweringSession, _until
from tests.teatree_agents.test_live_control_integration import _in_background
from tests.teatree_loop.slack_answer.test_coordinator_route import (
    RecordingBackend,
    _claimed_resident,
    _live_client,
    _lost_turn,
    _resident_live,
)

_SECOND_ADMIN = "U_SECOND_ADMIN"
_FACTORY_ROW = factory_row_anchor(overlay="", phase=COORDINATING_PHASE)


def _lived_an_hour(task: Task) -> None:
    now = timezone.now()
    Task.objects.filter(pk=task.pk).update(admitted_at=now - timedelta(hours=1))
    TaskAttempt.objects.filter(task=task).update(ended_at=now)


def _ended_at_once(task: Task, *, minutes_ago: int) -> None:
    then = timezone.now() - timedelta(minutes=minutes_ago)
    Task.objects.filter(pk=task.pk).update(admitted_at=then)
    TaskAttempt.objects.filter(task=task).update(started_at=then, ended_at=then)


class _RegistryClient:
    """The worker's live ingress, in process: the route reaches the real session registry without a socket."""

    unreachable: ClassVar[dict[str, str]] = {}

    def sessions(self) -> list[Any]:
        return list(shared_registry().sessions())

    def follow_up(self, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        return self._send(shared_registry().follow_up, task, text, command_id=command_id, wait=wait)

    def steer(self, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        return self._send(shared_registry().steer, task, text, command_id=command_id, wait=wait)

    @staticmethod
    def _send(send: Any, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        facts = shared_registry().facts(task)
        assert facts is not None
        fence = LiveFence(facts["attempt"], facts["generation"])
        return asyncio.run(send(task, text, command_id=command_id, wait=wait, fence=fence)).as_payload()


def _say(text: str, ts: str, *, user: str, channel: str, thread: str = "") -> None:
    row = PendingChatInjection.record(
        channel=channel,
        slack_ts=ts,
        text=text,
        overlay="",
        context=DmContext(user_id=user, thread_ts=thread, bot_mention=not channel.startswith("D")),
    )
    assert row is not None


class TestEveryAdminMessageReachesTheOneResidentSession(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        register_slack_person(_SECOND_ADMIN, superuser=True)
        self.backend = RecordingBackend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))
        self.enterContext(patch("teatree.loop.slack_answer.coordinator_route.LiveClient", _RegistryClient))
        self.draining = ""
        self.session = _AnsweringSession()
        started = keep_the_coordinator("")
        assert started is not None
        started.claim(claimed_by="worker")
        self.resident = started

    def drive(self) -> HarnessOutcome:
        try:
            runtime = HeartbeatRuntime(
                watchdog=LoopWatchdog(max_runtime_seconds=30),
                heartbeat_interval=0.05,
                renew_lease=lambda _task: None,
                drain_reason=lambda: self.draining,
                idle_policy=idle_policy_for(COORDINATING_PHASE, resident=True),
            )
            harness = OneSessionHarness(self.session)
            return asyncio.run(drive_with_heartbeat(self.resident, "p", ClaudeAgentOptions(), harness, runtime=runtime))
        finally:
            close_thread_db_connections()

    def idle(self) -> bool:
        return (shared_registry().facts(self.resident.pk) or {}).get("state") == "idle"

    def answered(self, *timestamps: str) -> bool:
        if self.idle():
            run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.backend)
        rows = PendingChatInjection.objects.filter(slack_ts__in=timestamps)
        return rows.count() == len(timestamps) and not rows.filter(answered_at__isnull=True).exists()

    def test_two_admins_in_two_channels_are_answered_in_their_own_threads_by_one_task(self) -> None:
        driven = _in_background(self.drive)
        self.addCleanup(lambda: setattr(self, "draining", self.draining or "the test ended"))
        _until(self.idle, "the keeper's coordinator did not go idle after its first turn")
        assert self.backend.replies == [], "the keeper's first turn answered nobody, so nothing may be posted"

        _say("what is running?", "300.1", user=OWNER_SLACK_ID, channel="D1")
        _say("<@BOT> and the deploy?", "400.2", user=_SECOND_ADMIN, channel="C2", thread="400.1")
        _until(lambda: self.answered("300.1", "400.2"), "both admin messages were not answered by the live session")

        answered_in = sorted((channel, ts) for channel, ts, _text in self.backend.replies)
        assert answered_in == [("C2", "400.2"), ("D1", "300.1")]
        assert not driven.done(), "the resident session closed between messages"
        assert list(Task.objects.filter(phase=COORDINATING_PHASE).values_list("pk", flat=True)) == [self.resident.pk]
        assert not DeferredQuestion.objects.exists()
        by_channel = {
            next(line for line in prompt.splitlines() if "Slack user" in line): prompt
            for prompt in self.session.prompts
        }
        dm_turn = next(prompt for where, prompt in by_channel.items() if "channel D1" in where)
        shared_turn = next(prompt for where, prompt in by_channel.items() if "channel C2" in where)
        assert "AUDIENCE. Your reply goes to the direct message D1: only the person who wrote it" in dm_turn
        assert "AUDIENCE. Your reply goes to the shared channel C2: everyone who can read that channel" in shared_turn
        assert AUDIENCE_RULE in dm_turn
        assert AUDIENCE_RULE in shared_turn

        self.draining = "this worker is quiescing for a rolling deploy"
        assert driven.result(timeout=10).stuck_reason is None


class _OneTurnSession(InterruptibleSession):
    """A harness session with no ``follow_up``: it ends after its first turn."""

    def __init__(self) -> None:
        super().__init__([], session_id=str(uuid.uuid4()))

    async def receive_response(self) -> AsyncIterator[Any]:
        text = json.dumps({"summary": "turn", "answer": {"no_reply": "nothing yet"}})
        yield assistant_text(text)
        yield result_message(session_id=self._session_id, result=text)


class TestOnlyASessionThatStaysOpenIsRespawned(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=RecordingBackend()))
        self.draining = ""

    def run_to_its_end(self, session: InterruptibleSession) -> Task:
        started = keep_the_coordinator("")
        assert started is not None
        Task.objects.filter(pk=started.pk).update(status=Task.Status.CLAIMED)
        resident = Task.objects.get(pk=started.pk)
        runtime = HeartbeatRuntime(
            watchdog=LoopWatchdog(max_runtime_seconds=30),
            heartbeat_interval=0.05,
            renew_lease=lambda _task: None,
            drain_reason=lambda: self.draining,
            idle_policy=idle_policy_for(COORDINATING_PHASE, resident=True),
        )
        driven = _in_background(
            lambda: asyncio.run(
                drive_with_heartbeat(resident, "p", ClaudeAgentOptions(), OneSessionHarness(session), runtime=runtime)
            )
        )
        if isinstance(session, _AnsweringSession):
            _until(
                lambda: (shared_registry().facts(resident.pk) or {}).get("state") == "idle",
                "the resident did not go idle after its first turn",
            )
            self.draining = "this worker is quiescing for a rolling deploy"
        assert driven.result(timeout=10).stuck_reason is None
        self.draining = ""
        TaskAttempt.objects.create(task=resident, agent_session_id=str(uuid.uuid4()), exit_code=0)
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.COMPLETED)
        return resident

    def test_a_session_that_idled_for_an_hour_and_was_drained_twice_in_a_row_is_respawned_at_once(self) -> None:
        _lived_an_hour(self.run_to_its_end(_AnsweringSession()))
        _lived_an_hour(self.run_to_its_end(_AnsweringSession()))

        assert keep_the_coordinator("") is not None

    def test_a_session_that_cannot_idle_is_not_restarted_at_once(self) -> None:
        self.run_to_its_end(_OneTurnSession())

        assert keep_the_coordinator("") is None
        assert resident_coordinators("").count() == 1


class TestAStoppedWorkersResidentCoordinatorLeavesTheQueueWhole(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=RecordingBackend()))
        self.addCleanup(process_exit.begin, "")
        started = keep_the_coordinator("")
        assert started is not None
        started.claim(claimed_by="worker")
        self.resident = started

    def stop_the_worker_then_record(self, session: InterruptibleSession, *, running: Callable[[], bool]) -> TaskAttempt:
        runtime = HeartbeatRuntime(
            watchdog=LoopWatchdog(max_runtime_seconds=30),
            heartbeat_interval=0.05,
            renew_lease=lambda _task: None,
            drain_reason=drain_reason_closing_connection,
            idle_policy=idle_policy_for(COORDINATING_PHASE, resident=True),
        )
        harness = OneSessionHarness(session)
        driven = _in_background(
            lambda: asyncio.run(
                drive_with_heartbeat(self.resident, "p", ClaudeAgentOptions(), harness, runtime=runtime)
            )
        )
        _until(running, "the resident coordinator did not reach the state the stop is delivered in")
        process_exit.begin("SIGTERM received")
        outcome = driven.result(timeout=10)
        salvage = CeilingSalvage(phase=COORDINATING_PHASE, lane="", provenance=DispatchProvenance())
        return record_outcome(self.resident, outcome, harness, salvage)

    def state(self) -> str:
        return (shared_registry().facts(self.resident.pk) or {}).get("state", "")

    def test_an_idle_one_completes_with_its_session_id(self) -> None:
        attempt = self.stop_the_worker_then_record(_AnsweringSession(), running=lambda: self.state() == "idle")
        self.resident.refresh_from_db()

        assert self.resident.status == Task.Status.COMPLETED
        assert (attempt.exit_code, attempt.agent_session_id) == (0, _SESSION)
        assert not self.resident.attempts.filter(error__startswith="checkpoint_parked").exists()

    def test_a_mid_turn_one_is_parked_pending_with_its_session_id(self) -> None:
        session_id = str(uuid.uuid4())
        mid_turn = InterruptibleSession([assistant_text("reading the board")], session_id=session_id)
        attempt = self.stop_the_worker_then_record(mid_turn, running=lambda: self.state() == "busy")
        self.resident.refresh_from_db()

        assert self.resident.status == Task.Status.PENDING
        assert attempt.error.startswith("checkpoint_parked: ")
        assert attempt.agent_session_id == session_id
        assert keep_the_coordinator("") is None


class _TurnDiesOnMessage(_AnsweringSession):
    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number

    async def receive_response(self) -> AsyncIterator[Any]:
        if len(self.prompts) == self.number:
            msg = "the worker restarted mid-turn"
            raise RuntimeError(msg)
        async for message in super().receive_response():
            yield message


class _ResidentHarness(TransactionTestCase):
    """A resident coordinator driven in the background with its answers posted to a recording Slack."""

    def setUp(self) -> None:
        super().setUp()
        self.backend = RecordingBackend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))
        self.enterContext(patch("teatree.loop.slack_answer.coordinator_route.LiveClient", _RegistryClient))
        self.enterContext(patch("teatree.loop.slack_answer.coordinator_keeper.get_all_overlays", return_value={"": 1}))
        self.enterContext(
            patch("teatree.loop.slack_answer.coordinator_keeper.messaging_from_overlay", return_value=self.backend)
        )
        self.draining = ""
        self.addCleanup(lambda: setattr(self, "draining", "the test ended"))

    def run_resident(
        self, session: _AnsweringSession, *, started: Task | None = None
    ) -> tuple[Task, Future[HarnessOutcome]]:
        [kept, *_] = keep_coordinators() or [started]
        assert kept is not None
        kept.claim(claimed_by="worker")
        resident = kept
        self.harness = OneSessionHarness(session)
        runtime = HeartbeatRuntime(
            watchdog=LoopWatchdog(max_runtime_seconds=30),
            heartbeat_interval=0.05,
            renew_lease=lambda _task: None,
            drain_reason=lambda: self.draining,
            idle_policy=idle_policy_for(COORDINATING_PHASE, resident=True),
        )
        driven = _in_background(
            lambda: asyncio.run(
                drive_with_heartbeat(resident, "p", ClaudeAgentOptions(), self.harness, runtime=runtime)
            )
        )
        _until(lambda: self.idle(resident), "the resident did not go idle after its first turn")
        return resident, driven

    @staticmethod
    def idle(task: Task) -> bool:
        return (shared_registry().facts(task.pk) or {}).get("state") == "idle"

    def cycle_while_idle(self, task: Task) -> bool:
        if self.idle(task):
            run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.backend)
        return True


class TestAMessageWhoseTurnDiedIsReplayedOnce(_ResidentHarness):
    @staticmethod
    def died(task: Task) -> None:
        TaskAttempt.objects.create(task=task, agent_session_id=str(uuid.uuid4()), exit_code=1, error="died")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        _lived_an_hour(task)

    def test_the_next_keeper_tick_replays_it_exactly_once_and_never_an_answered_one(self) -> None:
        first, driven = self.run_resident(_TurnDiesOnMessage(2))
        _say("what is running?", "300.1", user=OWNER_SLACK_ID, channel="D1")
        _until(lambda: self.cycle_while_idle(first) and len(self.backend.replies) == 1, "the first was not answered")
        _say("and the deploy?", "300.2", user=OWNER_SLACK_ID, channel="D1")
        _until(lambda: self.cycle_while_idle(first) and driven.done(), "the second message's turn did not die")
        assert self.backend.replies == [("D1", "300.1", "answer 2")]
        self.died(first)

        resumed = _AnsweringSession()
        second, _resumed_run = self.run_resident(resumed)
        _until(
            lambda: self.cycle_while_idle(second) and len(self.backend.replies) == 2,
            "the lost message was not replayed",
        )
        _until(lambda: self.idle(second), "the resident did not go idle after the replayed turn")
        self.cycle_while_idle(second)
        self.cycle_while_idle(second)

        assert self.backend.replies == [("D1", "300.1", "answer 2"), ("D1", "300.2", "answer 2")]
        assert [prompt for prompt in resumed.prompts if "and the deploy?" in prompt] == [resumed.prompts[0]]
        assert not [prompt for prompt in resumed.prompts if "what is running?" in prompt]
        assert PendingChatInjection.objects.get(slack_ts="300.2").answered_at is not None

    def test_a_replay_whose_turn_dies_too_is_never_replayed_again(self) -> None:
        first, driven = self.run_resident(_TurnDiesOnMessage(1))
        _say("and the deploy?", "300.2", user=OWNER_SLACK_ID, channel="D1")
        _until(lambda: self.cycle_while_idle(first) and driven.done(), "the message's turn did not die")
        self.died(first)
        second, replay = self.run_resident(_TurnDiesOnMessage(1))
        _until(lambda: self.cycle_while_idle(second) and replay.done(), "the replayed turn did not die")
        self.died(second)

        third = _AnsweringSession()
        latest, _run = self.run_resident(third)
        self.cycle_while_idle(latest)
        self.cycle_while_idle(latest)

        assert third.prompts == []
        assert self.backend.replies == []


class TestTheKeeperBeatNeverWaitsOnALiveSession(TestCase):
    def test_a_lost_turn_is_replayed_by_the_slack_cycle_and_the_beat_asks_no_live_session(self) -> None:
        backend = RecordingBackend()
        lost = _lost_turn("200.0")
        resident = _claimed_resident("300.0")
        client = _live_client(resident, "idle")

        with (
            patch("teatree.loop.slack_answer.coordinator_keeper.get_all_overlays", return_value={"": 1}),
            patch("teatree.loop.slack_answer.coordinator_keeper.messaging_from_overlay", return_value=backend),
            _resident_live(client),
        ):
            assert keep_coordinators() == []
            assert client.mock_calls == []
            run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend)

        assert [call.kwargs["command_id"] for call in client.follow_up.call_args_list] == [lost.command_id]


class TestTheKeeperKeepsOneCoordinator(TestCase):
    def test_it_starts_one_on_the_factory_row_with_no_requester_and_none_while_one_is_active(self) -> None:
        first = keep_the_coordinator("")

        assert first is not None
        assert (first.ticket.issue_url, first.ticket.requested_by) == (_FACTORY_ROW, "")
        assert first.slack_answer_context()["asker_level"] == "admin"
        assert keep_the_coordinator("") is None
        Task.objects.filter(pk=first.pk).update(status=Task.Status.CLAIMED)
        assert keep_the_coordinator("") is None

    def test_after_a_rotation_or_a_drain_the_next_one_resumes_the_same_conversation(self) -> None:
        ended = self.ended(Task.Status.COMPLETED)
        assert not deliver_turn_answer(ended, json.dumps({"summary": "s", "answer": {"no_reply": "nothing yet"}}))

        successor = keep_the_coordinator("")

        assert successor is not None
        assert (successor.parent_task_id, successor.session_continuation) == (
            ended.pk,
            Task.SessionContinuation.PARENT,
        )
        assert resume_session_id(successor) == self.session_id

    def test_after_a_rollover_the_next_generation_starts_a_fresh_conversation(self) -> None:
        ended = self.ended(Task.Status.COMPLETED)
        TaskAttempt.objects.filter(task=ended).update(result={"rolled_over": True})

        successor = keep_the_coordinator("")

        assert successor is not None
        assert (successor.parent_task_id, successor.session_continuation) == (None, Task.SessionContinuation.FRESH)
        assert resume_session_id(successor) == ""

    def test_after_a_stop_it_starts_none_until_the_owner_writes_and_his_message_resumes_the_same_conversation(
        self,
    ) -> None:
        stopped = self.ended(Task.Status.CLAIMED)
        record_cancel(stopped, "the owner said stop", source="owner")
        backend = RecordingBackend()

        assert keep_the_coordinator("") is None
        assert keep_the_coordinator("") is None
        _say("are you there?", "400.0", user=OWNER_SLACK_ID, channel="D1")
        run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend)

        [resumed] = resident_coordinators("").filter(status__in=Task.Status.active())
        assert (resumed.parent_task_id, resumed.session_continuation) == (stopped.pk, Task.SessionContinuation.PARENT)
        assert resume_session_id(resumed) == self.session_id

    def test_a_coordinator_that_died_after_a_turn_ended_is_restarted_and_resumes_its_conversation(self) -> None:
        died = self.ended(Task.Status.FAILED)
        assert not deliver_turn_answer(died, json.dumps({"summary": "s", "answer": {"no_reply": "nothing yet"}}))

        successor = keep_the_coordinator("")

        assert successor is not None
        assert successor.parent_task_id == died.pk
        assert resume_session_id(successor) == self.session_id

    def test_one_that_ended_at_once_is_restarted_after_a_delay_that_doubles_with_each_one_in_a_row(self) -> None:
        first = self.ended(Task.Status.FAILED, lived=False)
        assert keep_the_coordinator("") is None
        _ended_at_once(first, minutes_ago=6)
        second = self.ended(Task.Status.FAILED, lived=False)
        _ended_at_once(second, minutes_ago=6)
        assert keep_the_coordinator("") is None
        _ended_at_once(second, minutes_ago=11)

        assert keep_the_coordinator("") is not None

    def test_one_whose_session_ends_right_after_each_clean_first_turn_is_not_restarted_on_every_beat(self) -> None:
        started = []
        for _beat in range(4):
            if (task := keep_the_coordinator("")) is None:
                break
            started.append(task)
            TaskAttempt.objects.create(task=task, agent_session_id=str(uuid.uuid4()), exit_code=0)
            deliver_turn_answer(task, json.dumps({"summary": "s", "answer": {"no_reply": "nothing yet"}}))
            Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        assert len(started) == 1

    def test_time_spent_waiting_for_its_seat_is_not_time_lived(self) -> None:
        waited = self.ended(Task.Status.FAILED, lived=False)
        now = timezone.now()
        Task.objects.filter(pk=waited.pk).update(
            created_at=now - timedelta(minutes=10), admitted_at=now - timedelta(minutes=1)
        )
        TaskAttempt.objects.filter(task=waited).update(ended_at=now)

        assert keep_the_coordinator("") is None

    def test_one_that_ended_without_ever_running_is_spaced_like_a_quick_end(self) -> None:
        never_ran = keep_the_coordinator("")
        assert never_ran is not None
        Task.objects.filter(pk=never_ran.pk).update(status=Task.Status.FAILED)

        assert keep_the_coordinator("") is None
        Task.objects.filter(pk=never_ran.pk).update(created_at=timezone.now() - timedelta(minutes=6))
        assert keep_the_coordinator("") is not None

    def test_a_requeued_task_whose_latest_run_fails_at_once_is_a_quick_end_whatever_its_earlier_run_did(self) -> None:
        requeued = self.ended(Task.Status.FAILED, lived=False)
        now = timezone.now()
        long_ago = now - timedelta(minutes=30)
        TaskAttempt.objects.filter(task=requeued).update(started_at=long_ago, ended_at=long_ago)
        TaskAttempt.objects.create(task=requeued, agent_session_id=str(uuid.uuid4()), exit_code=1, ended_at=now)
        Task.objects.filter(pk=requeued.pk).update(admitted_at=now - timedelta(minutes=1))

        assert keep_the_coordinator("") is None
        assert [quick.ended_at for quick in quick_ends("")] == [now]

    def test_a_late_attempt_cannot_change_the_coordinator_restart_decision(self) -> None:
        ended = self.ended(Task.Status.FAILED)
        now = timezone.now()
        effective_start = now - timedelta(minutes=10)
        Task.objects.filter(pk=ended.pk).update(admitted_at=effective_start)
        TaskAttempt.objects.filter(task=ended).delete()
        for late, when in ((True, now - timedelta(minutes=1)), (False, now), (True, now)):
            TaskAttempt.objects.create(task=ended, ended_at=when, late_interruption=late)

        assert keep_the_coordinator("") is not None

    def test_every_quick_end_is_counted_however_many_coordinating_tasks_are_active(self) -> None:
        for _restart in range(5):
            _ended_at_once(self.ended(Task.Status.COMPLETED, lived=False), minutes_ago=61)
        newest = keep_the_coordinator("")
        assert newest is not None
        queued_behind = Task.objects.get(pk=newest.pk)
        queued_behind.pk = None
        queued_behind.save()

        assert len(quick_ends("")) == 5

    def test_a_running_coordinator_has_lived_from_its_admission_as_an_ended_one_has(self) -> None:
        backend = RecordingBackend()
        for _restart in range(3):
            _ended_at_once(self.ended(Task.Status.COMPLETED, lived=False), minutes_ago=61)
        restarted = keep_the_coordinator("")
        assert restarted is not None
        now = timezone.now()
        Task.objects.filter(pk=restarted.pk).update(
            status=Task.Status.CLAIMED, admitted_at=now - timedelta(minutes=6), claimed_at=now - timedelta(minutes=1)
        )

        run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend)

        assert not KnownIssue.objects.open().filter(kind=STALL_KIND).exists()

    def test_the_wait_stops_growing_at_one_hour(self) -> None:
        for _restart in range(6):
            _ended_at_once(self.ended(Task.Status.COMPLETED, lived=False), minutes_ago=61)

        assert keep_the_coordinator("") is not None

    def test_three_quick_ends_in_a_row_are_a_health_signal_until_a_resident_lives(self) -> None:
        backend = RecordingBackend()
        for _restart in range(3):
            _ended_at_once(self.ended(Task.Status.COMPLETED, lived=False), minutes_ago=61)
        restarted = keep_the_coordinator("")
        assert restarted is not None
        open_signals = KnownIssue.objects.open().filter(kind=STALL_KIND)

        run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend)
        while_restarting = list(open_signals.values_list("fingerprint", flat=True))
        Task.objects.filter(pk=restarted.pk).update(
            status=Task.Status.CLAIMED, admitted_at=None, claimed_at=timezone.now() - timedelta(minutes=6)
        )
        run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend)

        assert while_restarting == [f"{STALL_KIND}:restarts:"]
        assert not open_signals.exists()

    def test_a_first_turn_that_failed_after_the_harness_named_its_session_is_not_restarted_on_any_beat(self) -> None:
        started = []
        for _beat in range(4):
            if (task := keep_the_coordinator("")) is None:
                break
            started.append(task.pk)
            TaskAttempt.objects.create(task=task, agent_session_id=str(uuid.uuid4()), exit_code=1, error="API error")
            Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)

        assert len(started) == 1

    def test_one_that_failed_before_its_first_turn_is_not_restarted_so_a_failure_at_start_cannot_loop(self) -> None:
        never_ran = keep_the_coordinator("")
        assert never_ran is not None
        TaskAttempt.objects.create(task=never_ran, exit_code=1, error="the agent could not start")
        Task.objects.filter(pk=never_ran.pk).update(status=Task.Status.FAILED)

        assert keep_the_coordinator("") is None

    def test_every_end_of_a_quiet_resident_that_could_idle_is_followed_by_a_respawn(self) -> None:
        respawned = [self.ended(Task.Status.COMPLETED) for _drain in range(4)]

        assert [task.parent_task_id for task in respawned[1:]] == [task.pk for task in respawned[:-1]]

    def test_it_runs_only_for_overlays_that_reach_slack(self) -> None:
        overlays = {"with-slack": object(), "without-slack": object()}
        with (
            patch("teatree.loop.slack_answer.coordinator_keeper.get_all_overlays", return_value=overlays),
            patch(
                "teatree.loop.slack_answer.coordinator_keeper.messaging_from_overlay",
                side_effect=lambda name: RecordingBackend() if name == "with-slack" else None,
            ),
        ):
            started = keep_coordinators()

        assert [task.ticket.overlay for task in started] == ["with-slack"]
        assert not resident_coordinators("without-slack").exists()

    def ended(self, status: str, *, lived: bool = True) -> Task:
        task = keep_the_coordinator("")
        assert task is not None
        self.session_id = IssuedSession.objects.issue(task)
        TaskAttempt.objects.create(task=task, agent_session_id=self.session_id, exit_code=0)
        Task.objects.filter(pk=task.pk).update(status=status)
        if lived:
            _lived_an_hour(task)
        return Task.objects.get(pk=task.pk)


class _FillingSession(_AnsweringSession):
    """A coordinator whose conversation grows by 55k tokens a turn, served by a model with a 200k window."""

    async def receive_response(self) -> AsyncIterator[Any]:
        size = 55_000 * (len(self.prompts) + 1)
        async for message in super().receive_response():
            if isinstance(message, AssistantMessage):
                yield AssistantMessage(content=message.content, model="m", usage={"input_tokens": size})
            elif isinstance(message, ResultMessage):
                window = {"m": {"contextWindow": 200_000, "inputTokens": 1}}
                yield result_message(session_id=message.session_id, result=message.result, model_usage=window)
            else:
                yield message


class TestAResidentAtItsRolloverBoundHandsOverToTheNextGeneration(_ResidentHarness):
    def _record_the_end(self, resident: Task, driven: Future[HarnessOutcome]) -> TaskAttempt:
        salvage = CeilingSalvage(phase=COORDINATING_PHASE, lane="", provenance=DispatchProvenance())
        return record_outcome(resident, driven.result(timeout=10), self.harness, salvage)

    def test_a_message_sent_during_the_handover_is_answered_once_and_the_next_generation_starts_fresh(self) -> None:
        first, driven = self.run_resident(_FillingSession())
        _say("what is running?", "300.1", user=OWNER_SLACK_ID, channel="D1")
        _until(lambda: self.cycle_while_idle(first) and len(self.backend.replies) == 1, "the first was not answered")
        _say("and the deploy?", "300.2", user=OWNER_SLACK_ID, channel="D1")
        _until(lambda: self.cycle_while_idle(first) and driven.done(), "the resident did not hand over at its bound")

        ended = self._record_the_end(first, driven)
        _say("who is on call?", "300.3", user=OWNER_SLACK_ID, channel="D1")
        run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.backend)

        [started] = resident_coordinators("").filter(status__in=Task.Status.active())
        second, _run = self.run_resident(_AnsweringSession(), started=started)
        _until(
            lambda: self.cycle_while_idle(second) and len(self.backend.replies) == 3,
            "the message sent during the handover was not answered",
        )
        for _beat in range(3):
            assert keep_coordinators() == []
            self.cycle_while_idle(second)

        assert self.backend.replies == [
            ("D1", "300.1", "answer 2"),
            ("D1", "300.2", "answer 3"),
            ("D1", "300.3", "answer 1"),
        ]
        assert ended.result["rolled_over"] is True
        assert (second.parent_task_id, second.session_continuation) == (None, Task.SessionContinuation.FRESH)
        assert resident_coordinators("").count() == 2
        assert PendingChatInjection.objects.get(slack_ts="300.3").answered_at is not None
