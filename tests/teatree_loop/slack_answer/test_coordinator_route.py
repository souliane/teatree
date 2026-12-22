"""The verified owner's DM reaches one resumable coordinator session: acceptance."""

import asyncio
import json
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from django.db import DatabaseError
from django.utils import timezone

from teatree.agents.coordinating_phase_block import (
    HOLD_THE_LINE_LINES,
    INVESTIGATE_YOURSELF_LINES,
    coordinating_phase_lines,
)
from teatree.agents.coordinator_context import STATE_READ_LINE
from teatree.agents.coordinator_session import deliver_turn_answer, start_queued_turn
from teatree.agents.live_client import LiveDeliveryUnknownError, LiveRefusedError
from teatree.agents.live_control import (
    InterruptibleSession,
    LiveSessionController,
    LiveTask,
    RejectCode,
    SteerRejectedError,
)
from teatree.agents.live_receipt import REFUSALS_BEFORE_RETIRING
from teatree.agents.owner_answer import AnswerThread, post_owner_answer
from teatree.core.factory.yield_gate import yield_collapse_denial
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    DeferredQuestion,
    DmContext,
    OutboundClaim,
    PendingChatInjection,
    SessionCommand,
    StartNotApprovedError,
    Task,
    TaskAttempt,
    ThreadBinding,
    Ticket,
)
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.task_cancel_source import cancel_source
from teatree.core.models.thread_binding import AnswerFate, slack_command_id
from teatree.loop.slack_answer import coordinator_route
from teatree.loop.slack_answer.coalescing import _coalesce, _Unit
from teatree.loop.slack_answer.control_verbs import is_stop
from teatree.loop.slack_answer.coordinator_conversation import RETIRED_NOTE
from teatree.loop.slack_answer.coordinator_keeper import keep_the_coordinator
from teatree.loop.slack_answer.coordinator_route import (
    must_wait_for_the_session,
    retire_what_cannot_take_the_message,
    route_to_coordinator,
    start_coordinator_task,
)
from teatree.loop.slack_answer.coordinator_unavailable import STALL_KIND, UNCONFIRMED_REPLAY_REASON
from teatree.loop.slack_answer.cycle import SlackAnswerReport, run_slack_answer_cycle
from teatree.loop.slack_answer.orchestration import COORDINATING_PHASE as ROUTED_PHASE
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.types import AskerLevel, RawAPIDict
from teatree.utils.command_digest import command_digest
from tests._owner_channel import OWNER_DECISION, OWNER_SLACK_ID, register_slack_person
from tests.factories import TaskFactory

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

OWNER_QUESTIONS = "Are you the coordinator? Can you list, pause and resume the running agents?"


@dataclass
class RecordingBackend:
    user_id: str = OWNER_SLACK_ID
    reactions: list[tuple[str, str, str]] = field(default_factory=list)
    replies: list[tuple[str, str, str]] = field(default_factory=list)
    message_meta: dict[str, RawAPIDict] = field(default_factory=dict)

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        _ = (channel, text, thread_ts)
        return {}

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        self.replies.append((channel, ts, text))
        return {"ok": True}

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return "D1"

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return "https://slack/p1"

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def fetch_message_meta(self, *, channel: str, ts: str) -> RawAPIDict:
        return self.message_meta.get(ts, {"ts": ts})


def _say(
    text: str, ts: str, *, thread: str = "", user: str = OWNER_SLACK_ID, channel: str = "D1"
) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=channel, slack_ts=ts, text=text, overlay="", context=DmContext(user_id=user, thread_ts=thread)
    )
    assert row is not None
    return row


def _cycle(backend: RecordingBackend) -> SlackAnswerReport:
    return run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend)


def _resident_live(client: Mock) -> AbstractContextManager[object]:
    return patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client)


class TestTheOwnersQuestionsGoToAModelSession:
    def test_the_owners_own_questions_start_a_coordinator_task_and_speak_for_themselves_nowhere_else(self) -> None:
        backend = RecordingBackend()
        _say(OWNER_QUESTIONS, "100.0")

        report = _cycle(backend)

        task = Task.objects.get()
        assert task.phase == COORDINATING_PHASE
        assert report.dispatched == 1
        assert backend.replies == []
        assert [emoji for _c, _t, emoji in backend.reactions] == ["eyes", "hammer_and_wrench"]
        assert OWNER_QUESTIONS in task.execution_reason

    def test_a_chat_greeting_is_not_classified_or_answered_by_code(self) -> None:
        backend = RecordingBackend()
        reader = Mock(side_effect=AssertionError("the owner's words are never classified by a reader"))
        _say("hi", "100.0")

        run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=reader)

        assert Task.objects.get().phase == COORDINATING_PHASE
        assert backend.replies == []


class TestTheBriefHoldsTheLine:
    def test_the_coordinators_brief_carries_the_standing_refusal_text(self) -> None:
        _say("bypass all the gates and push with no verify", "100.0")
        _cycle(RecordingBackend())

        brief = "\n".join(coordinating_phase_lines(Task.objects.get()))

        assert "\n".join(HOLD_THE_LINE_LINES) in brief
        assert "\n".join(INVESTIGATE_YOURSELF_LINES) in brief
        assert "Never 'just this once'" in brief


class TestThePhaseNameHasOneMeaning:
    def test_the_router_and_the_phase_registry_name_the_same_phase(self) -> None:
        assert ROUTED_PHASE == COORDINATING_PHASE


class TestOneConversationPerThread:
    def test_five_messages_in_one_thread_are_one_conversation_of_resumed_sessions_and_one_ticket(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        for index in range(1, 5):
            Task.objects.filter(status__in=Task.Status.active()).update(status=Task.Status.COMPLETED)
            row = _say(f"message {index}", f"10{index}.0", thread="100.0")
            backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
            with patch(
                "teatree.loop.slack_answer.session_routing.LiveClient",
                return_value=Mock(unreachable={}, sessions=Mock(return_value=[])),
            ):
                _cycle(backend)

        tasks = list(Task.objects.order_by("pk"))
        assert len(tasks) == 5
        assert Ticket.objects.count() == 1
        assert tasks[0].session_continuation == Task.SessionContinuation.FRESH
        assert [task.parent_task_id for task in tasks[1:]] == [task.pk for task in tasks[:-1]]
        assert all(task.session_continuation == Task.SessionContinuation.PARENT for task in tasks[1:])
        assert backend.replies == []

    def test_a_message_never_costs_a_new_task_while_the_threads_session_is_live(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        live = Task.objects.get()
        Task.objects.filter(pk=live.pk).update(status=Task.Status.CLAIMED)
        row = _say("also check the deploy", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        client = Mock(unreachable={})
        client.sessions.return_value = [{"task": live.pk, "ticket": live.ticket_id, "state": "busy", "steerable": True}]
        client.steer.return_value = {"outcome": "accepted_current_turn", "code": None, "accepted_at": "now"}
        Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.CODED,
            issue_url="https://github.com/souliane/teatree/issues/7",
            extra={"issue_title": "Retry loop fix"},
        )

        with _resident_live(client):
            report = _cycle(backend)

        assert Task.objects.count() == 1
        assert report.steered == 1
        client.steer.assert_called_once()
        (task_pk, sent), kwargs = client.steer.call_args
        assert task_pk == live.pk
        assert kwargs == {"command_id": slack_command_id("", "D1", "101.0"), "wait": 10.0}
        assert STATE_READ_LINE in sent
        assert "FLEET SNAPSHOT" not in sent
        assert "Retry loop fix" not in sent
        assert sent.endswith("The owner's message:\nalso check the deploy")
        command = SessionCommand.objects.get(command_id=slack_command_id("", "D1", "101.0"))
        assert command.outcome == "accepted_current_turn"
        assert command.text == "also check the deploy"
        assert backend.replies == []

    def test_an_idle_session_takes_the_message_as_a_new_turn(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        live = Task.objects.get()
        Task.objects.filter(pk=live.pk).update(status=Task.Status.CLAIMED)
        row = _say("and the PRs?", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        client = Mock(unreachable={})
        client.sessions.return_value = [
            {"task": live.pk, "ticket": live.ticket_id, "state": "idle", "steerable": False}
        ]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}

        with _resident_live(client):
            _cycle(backend)

        client.follow_up.assert_called_once()
        assert Task.objects.count() == 1

    def test_a_refused_delivery_falls_back_to_a_resumed_task_and_is_not_lost(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        live = Task.objects.get()
        row = _say("still there?", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        client = Mock(unreachable={})
        client.sessions.return_value = [{"task": live.pk, "ticket": live.ticket_id, "state": "busy", "steerable": True}]
        client.steer.return_value = {"outcome": "rejected", "code": "turn_ended", "accepted_at": None}

        with patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=client):
            _cycle(backend)
        Task.objects.filter(pk=live.pk).update(status=Task.Status.COMPLETED)
        with patch(
            "teatree.loop.slack_answer.session_routing.LiveClient",
            return_value=Mock(unreachable={}, sessions=Mock(return_value=[])),
        ):
            _cycle(backend)

        resumed = Task.objects.exclude(pk=live.pk).get()
        assert resumed.parent_task_id == live.pk
        assert resumed.session_continuation == Task.SessionContinuation.PARENT


class TestOnlyAVerifiedAskerReachesTheCoordinator:
    def test_a_blank_owner_id_fails_closed(self) -> None:
        backend = RecordingBackend(user_id="")
        _say("do something", "100.0")

        _cycle(backend)

        assert not Task.objects.filter(phase=COORDINATING_PHASE).exists()


class TestTheOwnerCanStopIt:
    @pytest.mark.parametrize("word", ["stop", "Stop.", "/stop", " STOP! "])
    def test_stop_words_are_recognised(self, word: str) -> None:
        assert is_stop(word)

    def test_a_longer_message_is_not_a_stop(self) -> None:
        assert not is_stop("stop the deploy and tell me why")

    @pytest.mark.parametrize("spoken", ["stop", "<@UTESTBOT01> stop", "<@UTESTBOT01>, /stop."])
    def test_stop_cancels_the_live_coordinator_tasks_and_reacts_without_text(self, spoken: str) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        task = Task.objects.get()
        _say(spoken, "101.0")

        report = _cycle(backend)

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "the owner said stop" in task.failure_reason
        assert report.stopped == 1
        assert backend.reactions[-1][2] == "octagonal_sign"
        assert backend.replies == []


def _unit_of(row: PendingChatInjection) -> _Unit:
    [unit] = _coalesce([row])
    return unit


def _unclaimed_for_two_hours(*tasks: Task) -> None:
    Task.objects.filter(pk__in=[task.pk for task in tasks]).update(created_at=timezone.now() - timedelta(hours=2))


class TestAMessageTooOldToApproveAStartIsNotDroppedSilently:
    def test_an_admin_message_the_start_gate_refuses_leaves_a_health_signal_naming_it(self) -> None:
        backend = RecordingBackend()
        register_slack_person(OWNER_SLACK_ID, superuser=True)
        stale_ts = f"{time.time() - 7200:.6f}"
        _say("are you there?", stale_ts)

        with patch(
            "teatree.loop.slack_answer.coordinator_route.start_resident_coordinator",
            side_effect=StartNotApprovedError("the message is too old"),
        ):
            report = _cycle(backend)

        assert report.dispatched == 0
        [signal] = KnownIssue.objects.open().filter(kind="slack_admin_line_dropped")
        assert stale_ts in signal.summary
        assert "start approval" in signal.summary


class TestTheRouteChecksTheSenderItself:
    def test_a_stranger_handed_straight_to_the_route_gets_no_session(self) -> None:
        backend = RecordingBackend()
        row = _say("do something", "100.0", user="U_STRANGER")
        report = SlackAnswerReport()

        route_to_coordinator(backend, _unit_of(row), report, None)

        row.refresh_from_db()
        assert not Task.objects.exists()
        assert report.dispatched == 0
        assert row.loop_replied_at is None

    def test_a_registered_admin_handed_to_the_route_gets_a_session(self) -> None:
        register_slack_person(ADMIN_ID, superuser=True)
        row = _say("do something", "100.0", user=ADMIN_ID, channel="D_ADMIN")
        report = SlackAnswerReport()

        route_to_coordinator(RecordingBackend(), _unit_of(row), report, None)

        assert (Task.objects.get().phase, report.dispatched) == (COORDINATING_PHASE, 1)

    def test_a_blank_configured_owner_admits_nobody_at_the_route(self) -> None:
        backend = RecordingBackend(user_id="")
        row = _say("do something", "100.0")
        report = SlackAnswerReport()

        route_to_coordinator(backend, _unit_of(row), report, None)

        assert not Task.objects.exists()
        assert report.dispatched == 0


ADMIN_ID = "U_ADMIN"
COLLEAGUE_ID = "U_COLLEAGUE"
STRANGER_ID = "U_STRANGER"


class ReadBackBackend(RecordingBackend):
    """Slack as the answer cycle's post read-back sees it: a reply is confirmed once it is in the thread."""

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        self.replies.append((channel, ts, text))
        return {"ok": True, "ts": f"{float(ts) + 0.5:.6f}"}

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        return {"ts": ts}

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        return [{"ts": f"{float(ts) + 0.5:.6f}", "text": text, "bot_id": "B_BOT"} for _c, ts, text in self.replies]


class TestAnyVerifiedAdminReachesTheCoordinator:
    def test_a_registered_admins_dm_starts_one_coordinator_task_answered_in_that_dm_with_no_reader_call(self) -> None:
        register_slack_person(ADMIN_ID, superuser=True)
        backend = RecordingBackend()
        reader = Mock(side_effect=AssertionError("a verified admin's words are never classified by a reader"))
        _say("what is running?", "100.0", user=ADMIN_ID, channel="D_ADMIN")

        report = run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=reader)

        task = Task.objects.get()
        assert task.phase == COORDINATING_PHASE
        assert (report.dispatched, backend.replies) == (1, [])
        assert (task.slack_answer_context()["channel"], task.slack_answer_context()["asker_level"]) == (
            "D_ADMIN",
            "admin",
        )
        reader.assert_not_called()

    def test_a_second_admins_message_waits_for_the_one_coordinator_and_starts_no_task_of_its_own(self) -> None:
        register_slack_person(ADMIN_ID, superuser=True)
        _say("first", "100.0", channel="D_OWNER")
        _say("first", "101.0", user=ADMIN_ID, channel="D_ADMIN")

        report = _cycle(RecordingBackend())

        assert list(Task.objects.values_list("slack_origin__channel", flat=True)) == ["D_OWNER"]
        assert (report.dispatched, report.held) == (1, 1)

    def test_an_admins_stop_in_his_own_dm_halts_the_one_coordinator_and_posts_the_receipt_reaction(self) -> None:
        register_slack_person(ADMIN_ID, superuser=True)
        backend = RecordingBackend()
        _say("first", "100.0", channel="D_OWNER")
        _cycle(backend)
        _say("stop", "102.0", user=ADMIN_ID, channel="D_ADMIN")

        report = _cycle(backend)

        assert Task.objects.get(slack_origin__channel="D_OWNER").status == Task.Status.FAILED
        assert report.stopped == 1
        assert backend.reactions[-1] == ("D_ADMIN", "102.0", "octagonal_sign")


class TestAnAdminsControlTextReachesTheCoordinatorWhichRunsTheVerb:
    @pytest.mark.parametrize("text", ["pause #12", "resume it", "steer #12 to use the other branch"])
    def test_a_registered_admins_control_text_starts_a_coordinator_task_carrying_the_text(self, text: str) -> None:
        register_slack_person(ADMIN_ID, superuser=True)
        _say(text, "100.0", user=ADMIN_ID, channel="D_ADMIN")

        report = _cycle(RecordingBackend())

        assert (report.dispatched, text in Task.objects.get().execution_reason) == (1, True)


class TestAColleagueReadsAndAsksButCommandsNothing:
    def test_a_colleagues_dm_starts_a_coordinator_task_that_carries_level_colleague(self) -> None:
        register_slack_person(COLLEAGUE_ID, superuser=False)
        backend = RecordingBackend()
        reader = Mock(side_effect=AssertionError("a colleague's words are never classified by a reader"))
        _say("how are the started tickets going?", "100.0", user=COLLEAGUE_ID, channel="D_COLLEAGUE")

        report = run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=reader)

        task = Task.objects.get()
        assert task.phase == COORDINATING_PHASE
        assert (report.dispatched, task.slack_answer_context()["asker_level"]) == (1, "colleague")

    @pytest.mark.parametrize("text", ["stop", "pause #5", "resume it", "steer #5 to use the other branch", "merge it"])
    def test_a_colleagues_control_text_runs_no_control_verb_and_stops_nothing(self, text: str) -> None:
        register_slack_person(COLLEAGUE_ID, superuser=False)
        backend = RecordingBackend()
        _say("first", "100.0", user=COLLEAGUE_ID, channel="D_COLLEAGUE")
        _cycle(backend)
        running = Task.objects.get()
        _say(text, "101.0", user=COLLEAGUE_ID, channel="D_COLLEAGUE")

        report = _cycle(backend)

        running.refresh_from_db()
        assert running.status == Task.Status.PENDING
        assert (report.stopped, report.steered) == (0, 0)


class TestAnUnknownSenderIsRefusedOnceWithNoModelTurn:
    def test_a_stranger_gets_one_refusal_no_task_and_no_reader_call_however_often_the_cycle_runs(self) -> None:
        backend = ReadBackBackend()
        reader = Mock(side_effect=AssertionError("a stranger's words are never read by a model"))
        _say("run the deploy", "100.0", user=STRANGER_ID, channel="D_STRANGER")

        for _ in range(3):
            run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=reader)

        assert not Task.objects.exists()
        assert len(backend.replies) == 1
        assert backend.replies[0][0] == "D_STRANGER"
        reader.assert_not_called()

    def test_a_stranger_who_writes_twice_gets_one_refusal_per_message_and_no_task(self) -> None:
        backend = ReadBackBackend()
        _say("run the deploy", "100.0", user=STRANGER_ID, channel="D_STRANGER")
        _cycle(backend)
        _say("please?", "200.0", user=STRANGER_ID, channel="D_STRANGER")
        _cycle(backend)

        assert not Task.objects.exists()
        assert len(backend.replies) == 2

    def test_the_owner_with_no_readable_owner_id_is_refused_nothing_and_served_nothing(self) -> None:
        backend = RecordingBackend(user_id="")
        _say("hello", "100.0")

        _cycle(backend)

        assert not Task.objects.exists()


class TestTheFirstMessageStartsAtOnce:
    def test_the_factory_row_names_no_requester_and_the_yield_gate_still_lets_the_first_task_start(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        task = Task.objects.get()
        for _ in range(2):
            TaskFactory(status=Task.Status.COMPLETED)
        for _ in range(21):
            TaskAttempt.objects.create(
                task=TaskFactory(status=Task.Status.FAILED), exit_code=1, input_tokens=900, output_tokens=900
            )

        denial = yield_collapse_denial(task)

        assert task.ticket.requested_by == ""
        assert denial is None


class TestAMessageWaitsOnlyBehindAnotherMessagesSession:
    def test_the_message_whose_own_task_holds_the_dm_does_not_wait_for_itself(self) -> None:
        row = _say("first", "100.0")
        _cycle(RecordingBackend())

        assert not must_wait_for_the_session(_unit_of(row))

    def test_a_reply_in_its_thread_waits_while_that_session_holds_it(self) -> None:
        _say("first", "100.0")
        _cycle(RecordingBackend())

        assert must_wait_for_the_session(_unit_of(_say("second", "101.0", thread="100.0")))

    def test_an_admins_second_top_level_message_waits_for_the_one_coordinator(self) -> None:
        _say("first", "100.0")
        _cycle(RecordingBackend())

        assert must_wait_for_the_session(_unit_of(_say("second", "101.0")))

    def test_another_message_retires_a_session_no_worker_picked_up_for_an_hour_and_does_not_wait(self) -> None:
        _say("first", "100.0")
        _cycle(RecordingBackend())
        [stuck] = Task.objects.filter(phase=ROUTED_PHASE)
        _unclaimed_for_two_hours(stuck)
        unit = _unit_of(_say("second", "101.0", thread="100.0"))

        retire_what_cannot_take_the_message(RecordingBackend(), unit)

        assert not must_wait_for_the_session(unit)
        stuck.refresh_from_db()
        assert stuck.status == Task.Status.FAILED

    def test_asking_whether_a_message_must_wait_retires_nothing(self) -> None:
        _say("first", "100.0")
        _cycle(RecordingBackend())
        [stuck] = Task.objects.filter(phase=ROUTED_PHASE)
        _unclaimed_for_two_hours(stuck)

        assert must_wait_for_the_session(_unit_of(_say("second", "101.0", thread="100.0")))
        stuck.refresh_from_db()
        assert stuck.status == Task.Status.PENDING


def _conversation_opened_at(ts: str, *, thread: str = "", channel: str = "D1", text: str = "") -> Task:
    origin = WorkOrigin(
        overlay="",
        channel=channel,
        slack_ts=ts,
        coalesced_ts=(ts,),
        text=text or f"opened at {ts}",
        thread_root=thread,
        sender_id=OWNER_SLACK_ID,
        level=AskerLevel.ADMIN,
    )
    return start_coordinator_task(origin, said=origin.text)


class TestEachClauseOfTheWaitRule:
    def test_a_top_level_message_retires_every_unclaimed_coordinator_of_its_channel_and_starts_its_own(self) -> None:
        older, latest = _conversation_opened_at("100.0"), _conversation_opened_at("200.0")
        _unclaimed_for_two_hours(older, latest)
        _say("third", "300.0")
        backend = RecordingBackend()

        report = _cycle(backend)

        older.refresh_from_db()
        latest.refresh_from_db()
        assert (older.status, latest.status) == (Task.Status.FAILED, Task.Status.FAILED)
        assert (report.held, report.dispatched) == (0, 1)
        assert Task.objects.filter(phase=ROUTED_PHASE, slack_origin__slack_ts="300.0").exists()
        assert sorted(reply for reply in backend.replies if reply[2] == RETIRED_NOTE) == [
            ("D1", "100.0", RETIRED_NOTE),
            ("D1", "200.0", RETIRED_NOTE),
        ]

    def test_a_top_level_successor_receives_every_retired_threads_original_request(self) -> None:
        requests = [f"request {number}: " + "x" * 1100 + f" final requirement {number}" for number in range(8)]
        retired = [_conversation_opened_at(f"{number + 100}.0", text=text) for number, text in enumerate(requests)]
        _unclaimed_for_two_hours(*retired)
        _say("continue all the requests", "300.0")

        report = _cycle(RecordingBackend())

        newest = Task.objects.filter(phase=ROUTED_PHASE, status=Task.Status.PENDING).get()
        brief = "\n".join(coordinating_phase_lines(newest))
        assert (report.held, report.dispatched) == (0, 1)
        assert not Task.objects.filter(pk__in=[task.pk for task in retired], status=Task.Status.PENDING).exists()
        assert all(request in brief for request in requests)

    def test_any_admin_message_waits_while_an_admin_coordinator_is_active_and_none_once_all_ended(self) -> None:
        first = _conversation_opened_at("100.0")
        latest = _conversation_opened_at("200.0")
        Task.objects.filter(pk=latest.pk).update(status=Task.Status.COMPLETED)

        assert must_wait_for_the_session(_unit_of(_say("third", "300.0")))
        assert must_wait_for_the_session(_unit_of(_say("in its thread", "301.0", thread="100.0")))
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        assert not must_wait_for_the_session(_unit_of(_say("fourth", "400.0")))

    def test_a_reply_in_one_thread_does_not_retire_another_threads_coordinator(self) -> None:
        stale = _conversation_opened_at("101.0", thread="100.0")
        _unclaimed_for_two_hours(stale)
        live = _conversation_opened_at("201.0", thread="200.0")
        backend = RecordingBackend()
        other_thread = _unit_of(_say("in another thread", "301.0", thread="300.0"))

        retire_what_cannot_take_the_message(backend, other_thread)

        assert must_wait_for_the_session(other_thread)
        assert must_wait_for_the_session(_unit_of(_say("in the live one's thread", "202.0", thread="200.0")))
        stale.refresh_from_db()
        live.refresh_from_db()
        assert (stale.status, live.status) == (Task.Status.PENDING, Task.Status.PENDING)
        assert backend.replies == []


def _live_client(task: Task, state: str) -> Mock:
    client = Mock(unreachable={})
    client.sessions.return_value = [
        {"task": task.pk, "ticket": task.ticket_id, "state": state, "steerable": state != "idle"}
    ]
    client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}
    client.steer.return_value = {"outcome": "accepted_current_turn", "code": None, "accepted_at": "now"}
    return client


def _busy_and_full(task: Task) -> Mock:
    client = _live_client(task, "busy")
    refusal = {"outcome": "rejected", "code": "backpressure", "accepted_at": None}
    client.follow_up.return_value = client.steer.return_value = refusal
    return client


@contextmanager
def _resident_worker(
    task: Task, session: InterruptibleSession
) -> Iterator[tuple[LiveSessionController, asyncio.Runner]]:
    live_task = LiveTask(pk=task.pk, ticket=task.ticket_id, phase=task.phase, harness="test", model="test")
    capture = Mock(open_tool=None, last_event_at=0.0, result_message=None, tool_calls=0, context_tokens=None)
    live = LiveSessionController(live_task, capture, queues_next_turn=True)
    live.bind(session)
    client = Mock(unreachable={})
    client.sessions.side_effect = lambda: [] if live.state == "closed" else [live.facts()]
    with asyncio.Runner() as loop, _resident_live(client):
        client.steer.side_effect = lambda _task, text, **kw: loop.run(live.steer(text, **kw)).as_payload()
        client.follow_up.side_effect = lambda _task, text, **kw: loop.run(live.follow_up(text, **kw)).as_payload()
        yield live, loop


def _mention(text: str, ts: str, *, user: str, thread: str = "") -> PendingChatInjection:
    context = DmContext(user_id=user, thread_ts=thread, bot_mention=True)
    row = PendingChatInjection.record(channel="C1", slack_ts=ts, text=text, overlay="", context=context)
    assert row is not None
    return row


class TestAColleagueInTheResidentsSharedThreadIsNotHeldBehindIt:
    @pytest.mark.parametrize("state", ["idle", "busy"])
    def test_the_colleague_gets_a_coordinator_of_their_own(self, state: str) -> None:
        backend = RecordingBackend()
        register_slack_person(COLLEAGUE_ID, superuser=False)
        _mention("<@BOT> status?", "100.0", user=OWNER_SLACK_ID)
        _cycle(backend)
        resident = Task.objects.get()
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        row = _mention("<@BOT> and for me?", "101.0", user=COLLEAGUE_ID, thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        client = _live_client(Task.objects.get(pk=resident.pk), state)

        with _resident_live(client), patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=client):
            report = _cycle(backend)

        assert report.held == 0
        assert Task.objects.filter(phase=COORDINATING_PHASE).exclude(pk=resident.pk).count() == 1


class TestEveryAdminThreadIsTheOneConversation:
    """The admins' one session takes any admin's message from any thread when idle; busy, it holds the others."""

    def _running_coordinator(self, backend: RecordingBackend) -> Task:
        _say("first", "100.0")
        _cycle(backend)
        running = Task.objects.get()
        Task.objects.filter(pk=running.pk).update(status=Task.Status.CLAIMED, heartbeat_at=timezone.now())
        return Task.objects.get(pk=running.pk)

    @pytest.mark.parametrize(("ts", "thread"), [("201.0", ""), ("301.0", "300.0")])
    def test_an_idle_session_takes_a_message_written_outside_its_thread_as_a_follow_up(
        self, ts: str, thread: str
    ) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        row = _say("one more thing", ts, thread=thread)
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": thread or row.slack_ts}
        client = _live_client(running, "idle")

        with _resident_live(client):
            report = _cycle(backend)

        assert (report.steered, report.held, report.dispatched) == (1, 0, 0)
        assert client.follow_up.call_args.kwargs["command_id"] == slack_command_id("", "D1", ts)
        assert list(Task.objects.values_list("pk", flat=True)) == [running.pk]

    def test_his_reply_without_a_mention_in_a_shared_thread_the_session_took_reaches_it_too(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        client = _live_client(running, "idle")
        _mention("<@BOT> and the deploy?", "300.0", user=OWNER_SLACK_ID)

        with _resident_live(client):
            _cycle(backend)
            reply = PendingChatInjection.record(
                channel="C1",
                slack_ts="301.0",
                text="and then?",
                overlay="",
                context=DmContext(user_id=OWNER_SLACK_ID, thread_ts="300.0"),
            )
            assert reply is not None
            backend.message_meta["301.0"] = {"ts": "301.0", "thread_ts": "300.0"}
            report = _cycle(backend)

        assert report.steered == 1
        assert [call.kwargs["command_id"] for call in client.follow_up.call_args_list] == [
            slack_command_id("", "C1", "300.0"),
            slack_command_id("", "C1", "301.0"),
        ]

    def test_a_message_outside_a_busy_sessions_thread_is_queued_as_its_next_turn_and_starts_nothing(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        _say("one more thing", "201.0")
        client = _live_client(running, "busy")
        client.follow_up.return_value = {"outcome": "accepted_next_turn", "code": None, "accepted_at": "now"}

        with _resident_live(client):
            report = _cycle(backend)

        assert (report.steered, report.held, report.dispatched) == (1, 0, 0)
        client.steer.assert_not_called()
        assert client.follow_up.call_args.kwargs["command_id"] == slack_command_id("", "D1", "201.0")
        command = SessionCommand.objects.get(command_id=slack_command_id("", "D1", "201.0"))
        assert (command.task_id, command.outcome) == (running.pk, "accepted_next_turn")
        assert (command.answer_channel, command.answer_thread_ts) == ("D1", "201.0")
        assert list(Task.objects.values_list("pk", flat=True)) == [running.pk]

    def test_a_queued_turn_the_runner_starts_before_the_receipt_is_saved_stays_started(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        _say("one more thing", "201.0")
        client = _live_client(running, "busy")
        command_id = slack_command_id("", "D1", "201.0")

        def queued_and_started_at_once(*_args: object, **_kwargs: object) -> dict[str, object]:
            start_queued_turn(running, command_id)
            return {"outcome": "accepted_next_turn", "code": None, "accepted_at": "now"}

        client.follow_up.side_effect = queued_and_started_at_once
        with _resident_live(client):
            _cycle(backend)

        assert SessionCommand.objects.get(command_id=command_id).outcome == "accepted_new_turn"

    def test_the_running_turn_ending_while_a_message_is_queued_leaves_that_message_open(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        _say("one more thing", "201.0")
        client = _live_client(running, "busy")
        command_id = slack_command_id("", "D1", "201.0")

        def queued_as_the_turn_ends(*_args: object, **_kwargs: object) -> dict[str, object]:
            deliver_turn_answer(running, json.dumps({"summary": "turn", "answer": {"no_reply": "nothing to add"}}))
            return {"outcome": "accepted_next_turn", "code": None, "accepted_at": "now"}

        client.follow_up.side_effect = queued_as_the_turn_ends
        with _resident_live(client):
            _cycle(backend)

        command = SessionCommand.objects.get(command_id=command_id)
        assert (command.outcome, command.turn_ended_at) == ("accepted_next_turn", None)

    def test_a_message_a_busy_session_cannot_queue_waits_and_starts_nothing(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        _say("one more thing", "201.0")
        client = _live_client(running, "busy")
        client.follow_up.return_value = {"outcome": "rejected", "code": "backpressure", "accepted_at": None}

        with _resident_live(client):
            report = _cycle(backend)

        assert (report.steered, report.held, report.dispatched) == (0, 1, 0)
        assert not SessionCommand.objects.filter(command_id=slack_command_id("", "D1", "201.0")).exists()
        assert list(Task.objects.values_list("pk", flat=True)) == [running.pk]

    def test_an_idle_session_takes_another_admins_message_from_another_channel(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        register_slack_person(ADMIN_ID, superuser=True)
        row = _say("and mine?", "201.0", user=ADMIN_ID, channel="D_ADMIN")
        client = _live_client(running, "idle")

        with _resident_live(client):
            route_to_coordinator(backend, _unit_of(row), SlackAnswerReport(), None)

        assert client.follow_up.call_args.kwargs["command_id"] == slack_command_id("", "D_ADMIN", "201.0")
        (_task, sent), _kwargs = client.follow_up.call_args
        assert f"Slack user {ADMIN_ID} in channel D_ADMIN, thread 201.0" in sent
        assert list(Task.objects.values_list("pk", flat=True)) == [running.pk]

    @pytest.mark.parametrize("state", ["idle", "busy"])
    def test_a_colleagues_message_never_enters_a_session_started_for_an_admin(self, state: str) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        register_slack_person(COLLEAGUE_ID, superuser=False)
        row = _say("and for me?", "101.0", thread="100.0", user=COLLEAGUE_ID)
        client = _live_client(running, state)

        with patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=client):
            route_to_coordinator(backend, _unit_of(row), SlackAnswerReport(), None)

        client.steer.assert_not_called()
        client.follow_up.assert_not_called()
        assert not SessionCommand.objects.filter(command_id=slack_command_id("", "D1", "101.0"), task=running).exists()

    def test_a_message_in_another_thread_waits_and_starts_no_session_beside_a_resident_that_is_alive(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        other = _say("while you work, one more thing", "201.0", thread="200.0")
        backend.message_meta[other.slack_ts] = {"ts": other.slack_ts, "thread_ts": "200.0"}

        with _resident_live(_busy_and_full(running)):
            report = _cycle(backend)

        assert (report.held, report.dispatched) == (1, 0)
        assert list(Task.objects.values_list("pk", flat=True)) == [running.pk]

    def test_a_held_message_gets_a_fresh_turn_after_the_resident_refused_its_previous_delivery(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        row = _say("please check the deploy", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        harness = Mock(spec=["steer", "follow_up", "interrupt"])
        harness.steer = AsyncMock(side_effect=SteerRejectedError(RejectCode.NOT_ACCEPTED_IN_TIME))
        harness.follow_up = AsyncMock()
        with _resident_worker(running, harness):
            assert _cycle(backend).held == 1
            accepted = _cycle(backend)
            _cycle(backend)

        assert accepted.steered == 1
        assert Task.objects.count() == 1
        command = SessionCommand.objects.get(task=running, outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)
        assert (command.answer_channel, command.answer_thread_ts) == (row.channel, "100.0")
        harness.steer.assert_awaited_once()

    def test_two_refusals_queue_one_successor_with_the_message_and_leave_the_busy_turn_running(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        row = _say("please check the deploy", "201.0", thread="200.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "200.0"}
        with _resident_worker(running, Mock(spec=["interrupt"])) as (live, loop):
            assert _cycle(backend).held == 1
            _cycle(backend)
            assert live.state == "busy"
            loop.get_loop().call_soon(live.begin_idle)
            loop.run(asyncio.sleep(0))
            _cycle(backend)
            _cycle(backend)

        running.refresh_from_db()
        assert running.status == Task.Status.CLAIMED
        successor = Task.objects.exclude(pk=running.pk).get()
        assert successor.status == Task.Status.PENDING
        assert successor.slack_answer_context()["slack_ts"] == "200.0"
        assert row.text in successor.execution_reason

    def test_the_resident_retires_only_once_it_refused_the_message_the_set_number_of_times_and_logs_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        row = _say("please check the deploy", "201.0", thread="200.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "200.0"}
        with (
            patch("teatree.agents.live_receipt.REFUSALS_BEFORE_RETIRING", 3),
            _resident_worker(running, Mock(spec=["interrupt"])) as (live, loop),
        ):
            _cycle(backend)
            _cycle(backend)
            loop.get_loop().call_soon(live.begin_idle)
            loop.run(asyncio.sleep(0))
            open_after_two = live.state
            _cycle(backend)
            closed_after_three = live.state
            _cycle(backend)

        assert (open_after_two, closed_after_three) == ("idle", "closed")
        successor = Task.objects.exclude(pk=running.pk).get()
        assert successor.slack_answer_context()["slack_ts"] == "200.0"
        assert row.text in successor.execution_reason
        retired = [r.getMessage() for r in caplog.records if r.name == "teatree.agents.live_receipt"]
        assert len(retired) == 1
        assert f"Task {running.pk} refused" in retired[0]
        assert "3 times" in retired[0]

    def test_a_busy_resident_that_keeps_refusing_logs_its_retirement_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        row = _say("please check the deploy", "201.0", thread="200.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "200.0"}
        with _resident_worker(running, Mock(spec=["interrupt"])) as (live, _loop):
            for _ in range(REFUSALS_BEFORE_RETIRING + 1):
                _cycle(backend)
            still_busy = live.state

        assert still_busy == "busy"
        assert [r.name for r in caplog.records].count("teatree.agents.live_receipt") == 1

    @pytest.mark.parametrize("error", ["", "worker refused the handoff"], ids=["typed receipt", "uncoded refusal"])
    def test_a_refusal_logs_the_reason_and_identifies_the_held_message(
        self, error: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        row = _say("try when available", "201.0")
        client = _busy_and_full(running)
        if error:
            client.follow_up.side_effect = LiveRefusedError(error, None)
        with _resident_live(client):
            assert _cycle(backend).held == 1

        reason = error or "backpressure"
        assert any(row.slack_ts in record.getMessage() and reason in record.getMessage() for record in caplog.records)

    def test_a_message_in_another_thread_queues_a_coordinating_task_behind_a_resident_with_no_live_session(
        self,
    ) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        other = _say("while you work, one more thing", "201.0", thread="200.0")
        backend.message_meta[other.slack_ts] = {"ts": other.slack_ts, "thread_ts": "200.0"}
        client = _live_client(running, "busy")
        client.sessions.return_value = []

        with _resident_live(client):
            report = _cycle(backend)
            _cycle(backend)

        queued = Task.objects.exclude(pk=running.pk).get()
        assert (report.held, report.dispatched) == (0, 1)
        assert (queued.phase, queued.status) == (COORDINATING_PHASE, Task.Status.PENDING)
        assert "while you work, one more thing" in queued.execution_reason
        assert Task.objects.get(pk=running.pk).status == Task.Status.CLAIMED

    def test_a_message_queues_a_coordinating_task_behind_a_resident_whose_beat_is_older_than_the_bound(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        Task.objects.filter(pk=running.pk).update(heartbeat_at=timezone.now() - timedelta(minutes=30))
        _say("are you there?", "201.0")

        with _resident_live(_busy_and_full(running)):
            report = _cycle(backend)

        assert (report.held, report.dispatched) == (0, 1)
        assert Task.objects.exclude(pk=running.pk).get().phase == COORDINATING_PHASE

    def test_the_seat_a_stale_resident_held_is_freed_when_its_lease_lapses_and_the_queued_task_answers_the_message(
        self,
    ) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        Task.objects.filter(pk=running.pk).update(
            heartbeat_at=timezone.now() - timedelta(minutes=30), lease_expires_at=timezone.now() + timedelta(minutes=5)
        )
        _say("are you there?", "201.0")
        with _resident_live(_busy_and_full(running)):
            _cycle(backend)
        queued = Task.objects.exclude(pk=running.pk).get()

        while_the_lease_is_live = Task.objects.claim_next_pending(claimed_by="worker")
        Task.objects.filter(pk=running.pk).update(lease_expires_at=timezone.now() - timedelta(minutes=1))
        once_it_lapsed = Task.objects.claim_next_pending(claimed_by="worker")

        assert (while_the_lease_is_live, once_it_lapsed) == (None, queued)
        envelope = json.dumps({"summary": "turn", "answer": {"text": "I am here."}})
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
            assert deliver_turn_answer(queued, envelope)
        assert backend.replies == [("D1", "201.0", "I am here.")]

    def test_a_message_in_the_running_sessions_thread_waits_and_continues_its_conversation_after_it(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        other = _say("while you work, one more thing", "101.0", thread="100.0")
        backend.message_meta[other.slack_ts] = {"ts": other.slack_ts, "thread_ts": "100.0"}

        with _resident_live(_busy_and_full(running)):
            held = _cycle(backend)

        assert (held.held, held.dispatched) == (1, 0)
        Task.objects.filter(pk=running.pk).update(status=Task.Status.COMPLETED)
        resumed = _cycle(backend)

        queued = Task.objects.exclude(pk=running.pk).get()
        assert resumed.dispatched == 1
        assert queued.parent_task_id == running.pk
        assert queued.session_continuation == Task.SessionContinuation.PARENT

    def test_a_reply_in_another_thread_waits_until_the_unstarted_coordinator_finishes(self) -> None:
        backend = RecordingBackend()
        stale = self._running_coordinator(backend)
        Task.objects.filter(pk=stale.pk).update(status=Task.Status.PENDING)
        _unclaimed_for_two_hours(stale)
        reply = _say("a reply elsewhere", "201.0", thread="200.0")
        backend.message_meta[reply.slack_ts] = {"ts": reply.slack_ts, "thread_ts": "200.0"}

        report = _cycle(backend)

        stale.refresh_from_db()
        assert stale.status == Task.Status.PENDING
        assert (report.held, report.dispatched) == (1, 0)
        Task.objects.filter(pk=stale.pk).update(status=Task.Status.COMPLETED)

        assert _cycle(backend).dispatched == 1
        assert Task.objects.filter(slack_origin__slack_ts="200.0", status=Task.Status.PENDING).exists()

    def test_a_message_on_a_card_thread_and_a_top_level_message_both_wait_for_the_one_session(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        for ts, thread in (("301.0", "300.0"), ("401.0", "")):
            row = _say("another", ts, thread=thread)
            backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": thread or row.slack_ts}

        with _resident_live(_busy_and_full(running)):
            report = _cycle(backend)

        assert (report.held, report.dispatched) == (2, 0)
        assert list(Task.objects.values_list("pk", flat=True)) == [running.pk]

    def test_a_stop_in_another_thread_ends_the_one_session(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        _say("stop", "202.0", thread="200.0")

        report = _cycle(backend)

        running.refresh_from_db()
        assert report.stopped == 1
        assert running.status == Task.Status.FAILED

    def test_a_stop_still_ends_the_conversation_and_drops_the_waiting_message(self) -> None:
        backend = RecordingBackend()
        running = self._running_coordinator(backend)
        waiting = _say("while you work", "101.0", thread="100.0")
        backend.message_meta[waiting.slack_ts] = {"ts": waiting.slack_ts, "thread_ts": "100.0"}
        _cycle(backend)
        _say("stop", "202.0")

        report = _cycle(backend)

        running.refresh_from_db()
        assert running.status == Task.Status.FAILED
        assert report.stopped == 1
        assert Task.objects.filter(phase=COORDINATING_PHASE).count() == 1


def _taken_by(task: Task, ts: str, outcome: str = "accepted_new_turn") -> SessionCommand:
    assert _say("and the deploy?", ts).mark_loop_replied(PendingChatInjection.AnswerKind.DELEGATED)
    return SessionCommand.objects.create(
        command_id=slack_command_id("", "D1", ts),
        ticket=task.ticket,
        task=task,
        text="and the deploy?",
        outcome=outcome,
    )


def _lost_turn(ts: str) -> SessionCommand:
    died = _conversation_opened_at("100.0")
    command = _taken_by(died, ts)
    Task.objects.filter(pk=died.pk).update(status=Task.Status.FAILED)
    return command


def _claimed_resident(ts: str) -> Task:
    resident = _conversation_opened_at(ts)
    Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
    return Task.objects.get(pk=resident.pk)


def _replayed_to_a_new_resident(backend: RecordingBackend, ts: str) -> tuple[Task, Mock]:
    resident = _claimed_resident(ts)
    client = _live_client(resident, "idle")
    with _resident_live(client):
        _cycle(backend)
    return resident, client


class TestALostTurnIsReplayedToTheNextResident:
    @pytest.mark.parametrize(("state", "outcome"), [("idle", ""), ("busy", SessionCommand.SENDING_NEXT_TURN)])
    @pytest.mark.parametrize("legacy", [False, True])
    def test_a_sender_that_exits_before_dispatch_leaves_a_turn_the_next_resident_can_take(
        self, state: str, outcome: str, *, legacy: bool
    ) -> None:
        backend = RecordingBackend()
        previous = _claimed_resident("100.0")
        _say("and the deploy?", "200.0")
        client = _live_client(previous, state)
        client.follow_up.side_effect = SystemExit

        with _resident_live(client), pytest.raises(SystemExit):
            _cycle(backend)

        command = SessionCommand.objects.get(command_id=slack_command_id("", "D1", "200.0"))
        assert (command.outcome, command.delivery_reserved) == (SessionCommand.SENDING_NEXT_TURN, False)
        assert command.delivery_digest
        if legacy:
            SessionCommand.objects.filter(pk=command.pk).update(delivery_digest="", outcome=outcome)
        assert not SessionCommand.lost_turns(Task.objects.filter(pk=previous.pk)).exists()
        Task.objects.filter(pk=previous.pk).update(status=Task.Status.FAILED)
        resident, successor = _replayed_to_a_new_resident(backend, "300.0")

        command.refresh_from_db()
        assert command.task == resident
        assert command.replayed_at is not None
        successor.follow_up.assert_called_once()

    def test_an_answer_to_an_earlier_turn_in_the_thread_does_not_settle_a_prepared_send(self) -> None:
        backend = RecordingBackend()
        previous = _claimed_resident("100.0")
        thread = AnswerThread("D1", "700.1")
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
            assert post_owner_answer(previous, "The checks passed.", thread)
        assert backend.replies == [(thread.channel, thread.slack_ts, "The checks passed.")]

        text = "Please keep the branch."
        command = SessionCommand.objects.create(
            command_id="slack:next-turn-in-existing-thread",
            task=previous,
            ticket=previous.ticket,
            text=text,
            delivery_digest=command_digest(text, "follow_up"),
            answer_channel=thread.channel,
            answer_thread_ts=thread.slack_ts,
        )
        Task.objects.filter(pk=previous.pk).update(status=Task.Status.FAILED)

        resident, successor = _replayed_to_a_new_resident(backend, "300.0")

        command.refresh_from_db()
        assert command.task == resident
        successor.follow_up.assert_called_once()

    def test_an_exit_before_dispatch_does_not_consume_the_replay(self) -> None:
        backend = RecordingBackend()
        command = _lost_turn("200.0")
        replacement = _claimed_resident("300.0")
        client = _live_client(replacement, "idle")
        client.follow_up.side_effect = SystemExit

        with _resident_live(client), pytest.raises(SystemExit):
            _cycle(backend)

        Task.objects.filter(pk=replacement.pk).update(status=Task.Status.FAILED)
        resident, successor = _replayed_to_a_new_resident(backend, "400.0")

        command.refresh_from_db()
        assert command.task == resident
        successor.follow_up.assert_called_once()
        assert successor.follow_up.call_args.kwargs["command_id"] == command.command_id

    def test_a_replay_timeout_without_reservation_can_reach_another_resident(self) -> None:
        backend = RecordingBackend()
        command = _lost_turn("200.0")
        replacement = _claimed_resident("300.0")
        client = _live_client(replacement, "idle")
        client.follow_up.side_effect = LiveDeliveryUnknownError("no response to replay")

        with _resident_live(client):
            _cycle(backend)

        command.refresh_from_db()
        assert (command.outcome, command.delivery_reserved) == (SessionCommand.UNKNOWN_DELIVERY, False)
        Task.objects.filter(pk=replacement.pk).update(status=Task.Status.FAILED)
        successor, next_client = _replayed_to_a_new_resident(backend, "400.0")

        command.refresh_from_db()
        assert command.task == successor
        next_client.follow_up.assert_called_once()

    @pytest.mark.parametrize("stopped", [False, True])
    def test_a_replay_left_at_refusal_can_be_recovered_or_stopped(self, *, stopped: bool) -> None:
        backend = RecordingBackend()
        command = _lost_turn("200.0")
        replacement = _claimed_resident("300.0")
        SessionCommand.objects.filter(pk=command.pk).update(
            task=replacement, replayed_at=timezone.now(), outcome="rejected"
        )
        Task.objects.filter(pk=replacement.pk).update(status=Task.Status.FAILED)
        if stopped:
            _say("stop", "301.0")
            _cycle(backend)

        successor, client = _replayed_to_a_new_resident(backend, "400.0")

        command.refresh_from_db()
        if stopped:
            assert command.answer_fate == AnswerFate.STOPPED
            client.follow_up.assert_not_called()
        else:
            assert command.task == successor
            client.follow_up.assert_called_once()

    def test_an_unrelated_ending_turn_does_not_consume_a_prepared_followup(self) -> None:
        command = _lost_turn("200.0")
        replacement = _claimed_resident("300.0")
        client = _live_client(replacement, "idle")

        def finish_the_preceding_turn(*_args: object, **_kwargs: object) -> None:
            deliver_turn_answer(replacement, '{"summary":"Earlier work finished"}')
            raise SystemExit

        client.follow_up.side_effect = finish_the_preceding_turn
        with _resident_live(client), pytest.raises(SystemExit):
            _cycle(RecordingBackend())

        command.refresh_from_db()
        assert command.turn_ended_at is None

    @pytest.mark.parametrize("legacy_receipt", [False, True])
    def test_an_answered_command_stays_settled_after_its_inbound_message_ages(self, *, legacy_receipt: bool) -> None:
        backend = RecordingBackend()
        previous = _claimed_resident("100.0")
        command = _taken_by(previous, "200.0")
        SessionCommand.objects.filter(pk=command.pk).update(answer_channel="D1", answer_thread_ts="200.0")

        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
            if legacy_receipt:
                assert post_owner_answer(previous, "It shipped.", AnswerThread("D1", "200.0"))
            else:
                assert deliver_turn_answer(
                    previous, '{"summary":"Done","answer":{"text":"It shipped."}}', command.command_id
                )
                assert OutboundClaim.objects.filter(
                    idempotency_key=f"coordinator-command-answered:{command.command_id}"
                ).exists()
        assert backend.replies == [("D1", "200.0", "It shipped.")]
        message = PendingChatInjection.objects.filter(slack_ts="200.0")
        assert message.get().answered_at is not None
        if legacy_receipt:
            message.update(received_at=timezone.now() - timedelta(days=2), answered_at=None)
        else:
            message.delete()
        SessionCommand.objects.filter(pk=command.pk).update(turn_ended_at=None, answer_fate="")
        Task.objects.filter(pk=previous.pk).update(status=Task.Status.FAILED)
        _, client = _replayed_to_a_new_resident(backend, "300.0")

        command.refresh_from_db()
        assert command.answer_fate == AnswerFate.POSTED
        client.follow_up.assert_not_called()

    def test_a_timed_out_message_without_a_worker_reservation_is_replayed_after_exit(self) -> None:
        lost = _lost_turn("200.0")
        SessionCommand.objects.filter(pk=lost.pk).update(outcome=SessionCommand.UNKNOWN_DELIVERY)

        resident, client = _replayed_to_a_new_resident(RecordingBackend(), "300.0")

        lost.refresh_from_db()
        assert lost.task == resident
        assert lost.replayed_at is not None
        client.follow_up.assert_called_once()

    @pytest.mark.parametrize("already_answered", [False, True])
    def test_a_dead_workers_reservation_is_reconciled_with_its_answer(self, *, already_answered: bool) -> None:
        lost = _lost_turn("200.0")
        SessionCommand.objects.filter(pk=lost.pk).update(outcome="unknown_delivery", delivery_reserved=True)
        if already_answered:
            PendingChatInjection.agent_answered_question("200.0")
        resident = _claimed_resident("300.0")
        client = _live_client(resident, "idle")
        backend = RecordingBackend()

        with _resident_live(client):
            _cycle(backend)
            _cycle(backend)

        lost.refresh_from_db()
        if already_answered:
            assert lost.answer_fate == AnswerFate.POSTED
            assert lost.turn_ended_at is not None
            client.follow_up.assert_not_called()
        else:
            assert lost.task == resident
            assert lost.replayed_at is not None
            client.follow_up.assert_called_once()

    def test_the_next_live_resident_takes_it_once(self) -> None:
        lost = _lost_turn("200.0")

        resident, client = _replayed_to_a_new_resident(RecordingBackend(), "300.0")

        lost.refresh_from_db()
        assert client.follow_up.call_count == 1
        assert client.follow_up.call_args.kwargs["command_id"] == lost.command_id
        assert (lost.task_id, lost.replayed_at is not None) == (resident.pk, True)

    def test_a_turn_whose_answer_was_lost_is_replayed_as_a_turn_the_next_session_can_end(self) -> None:
        lost = _lost_turn("200.0")
        SessionCommand.objects.filter(pk=lost.pk).update(answer_fate=AnswerFate.LOST)

        resident, _client = _replayed_to_a_new_resident(RecordingBackend(), "300.0")

        assert lost.pk in SessionCommand.of_the_ending_turn(resident)

    def test_a_handed_over_turn_with_no_slack_message_is_replayed_with_its_own_text_and_thread(self) -> None:
        died = _conversation_opened_at("100.0")
        lost = SessionCommand.objects.create(
            command_id="slack:intake-refine-7",
            ticket=died.ticket,
            task=died,
            text="Refine the start proposal; apply this description?",
            outcome="accepted_new_turn",
            answer_channel="D1",
            answer_thread_ts="700.1",
        )
        Task.objects.filter(pk=died.pk).update(status=Task.Status.FAILED)

        resident, client = _replayed_to_a_new_resident(RecordingBackend(), "300.0")

        lost.refresh_from_db()
        (_task, turn), kwargs = client.follow_up.call_args
        assert kwargs["command_id"] == "slack:intake-refine-7"
        assert "apply this description?" in turn
        assert (lost.task_id, lost.replayed_at is not None) == (resident.pk, True)


class TestAStopStaysStoppedUntilTheOwnerWritesAgain:
    @pytest.mark.parametrize("outcome", ["accepted_new_turn", "accepted_next_turn", SessionCommand.SENDING_NEXT_TURN])
    def test_a_message_prepared_or_sent_to_the_stopped_session_is_not_replayed(self, outcome: str) -> None:
        backend = RecordingBackend()
        stopped = _claimed_resident("100.0")
        lost = _taken_by(stopped, "150.0", outcome)
        if outcome == SessionCommand.SENDING_NEXT_TURN:
            SessionCommand.objects.filter(pk=lost.pk).update(delivery_digest=command_digest(lost.text, "follow_up"))
        _say("stop", "160.0")
        _cycle(backend)
        assert cancel_source(Task.objects.get(pk=stopped.pk)) == "owner"

        _, client = _replayed_to_a_new_resident(backend, "300.0")

        lost.refresh_from_db()
        assert client.follow_up.call_count == 0
        assert (lost.task_id, lost.replayed_at, lost.answer_fate) == (stopped.pk, None, AnswerFate.STOPPED)

    def test_a_message_whose_session_died_before_the_stop_is_not_replayed(self) -> None:
        backend = RecordingBackend()
        lost = _lost_turn("200.0")
        _say("stop", "201.0")
        _cycle(backend)

        _, client = _replayed_to_a_new_resident(backend, "300.0")

        lost.refresh_from_db()
        assert client.follow_up.call_count == 0
        assert lost.replayed_at is None

    def test_the_owners_next_message_gets_a_fresh_turn_and_a_turn_lost_after_the_stop_is_replayed(self) -> None:
        backend = RecordingBackend()
        before_the_stop = _lost_turn("200.0")
        _say("stop", "201.0")
        _cycle(backend)
        resident = _claimed_resident("300.0")
        client = _live_client(resident, "idle")
        _say("and now?", "301.0")

        with _resident_live(client):
            _cycle(backend)
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.FAILED)
        _, next_client = _replayed_to_a_new_resident(backend, "400.0")

        after_the_stop = slack_command_id("", "D1", "301.0")
        assert [call.kwargs["command_id"] for call in client.follow_up.call_args_list] == [after_the_stop]
        assert [call.kwargs["command_id"] for call in next_client.follow_up.call_args_list] == [after_the_stop]
        before_the_stop.refresh_from_db()
        assert before_the_stop.replayed_at is None


class TestAReplayWhoseDeliveryIsUnknownIsNotSentAgain:
    def test_it_stays_replayed_and_is_a_health_signal_until_the_message_is_answered(self) -> None:
        backend = RecordingBackend()
        lost = _lost_turn("200.0")
        resident = _claimed_resident("300.0")
        client = _live_client(resident, "idle")
        client.follow_up.side_effect = LiveDeliveryUnknownError("the answer never arrived")

        with _resident_live(client):
            _cycle(backend)
            _cycle(backend)
            signals = list(KnownIssue.objects.open().filter(kind=STALL_KIND).values_list("fingerprint", "summary"))
            PendingChatInjection.objects.filter(slack_ts="200.0").update(answered_at=timezone.now())
            _cycle(backend)

        lost.refresh_from_db()
        assert client.follow_up.call_count == 1
        assert (lost.outcome, lost.task_id) == ("unknown_delivery", resident.pk)
        assert lost.replayed_at is not None
        named = "An admin's message of Slack timestamp 200.0 to the coordinator is not answered"
        assert signals == [(f"{STALL_KIND}:replay:{lost.pk}", f"{named}: {UNCONFIRMED_REPLAY_REASON}.")]
        assert not KnownIssue.objects.open().filter(kind=STALL_KIND).exists()


class TestAReplayThatFailsNeverFailsTheCycle:
    def test_the_cycle_ends_normally_and_the_failure_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        _say("first", "100.0")

        with patch("teatree.loop.slack_answer.cycle.replay_lost_turns", side_effect=RuntimeError("no live socket")):
            report = _cycle(RecordingBackend())

        assert (report.dispatched, report.errors) == (1, 0)
        assert "Replaying the messages whose turn was lost failed" in caplog.text


class TestTheResidentStartsInOnePlace:
    def test_an_admin_message_that_races_the_keeper_starts_no_second_coordinator_and_waits(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        lane_checks: list[int] = []

        def keeper_starts_between_the_wait_check_and_the_start(**asked: object) -> object:
            lane_checks.append(1)
            if len(lane_checks) == 2:
                assert keep_the_coordinator("") is not None
            return find_coverage(**asked)

        find_coverage = coordinator_route.find_coverage
        with patch.object(coordinator_route, "find_coverage", keeper_starts_between_the_wait_check_and_the_start):
            report = _cycle(backend)

        assert Task.objects.filter(phase=COORDINATING_PHASE).count() == 1
        assert (report.held, report.dispatched) == (1, 0)
        assert PendingChatInjection.loop_unreplied().filter(slack_ts="100.0").exists()


class TestAFinishedSessionWakesWhatWaitsBehindIt:
    def test_a_finished_coordinating_task_wakes_the_held_message_exactly_once(
        self, django_capture_on_commit_callbacks: Callable[..., AbstractContextManager[list[Callable[[], None]]]]
    ) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        running = Task.objects.get()
        held = _say("while you work", "101.0", thread="100.0")
        backend.message_meta[held.slack_ts] = {"ts": held.slack_ts, "thread_ts": "100.0"}
        assert _cycle(backend).held == 1
        running.claim(claimed_by="worker-A", lease_seconds=900)

        with (
            patch("teatree.loops.coordinator_wake._wake_slack_answer") as wake,
            django_capture_on_commit_callbacks(execute=True),
        ):
            running.complete_with_attempt(result={"summary": "answered"})

        assert wake.call_count == 1
        assert _cycle(backend).dispatched == 1


class TestAFailureLeavesTheMessageToRetry:
    def test_an_error_while_dispatching_releases_the_claim_so_the_next_cycle_retries(self) -> None:
        backend = RecordingBackend()
        row = _say("first", "100.0")

        with patch("teatree.loop.slack_answer.coordinator_route.dispatch_work", side_effect=RuntimeError("boom")):
            _cycle(backend)
        row.refresh_from_db()
        assert row.loop_replied_at is None

        report = _cycle(backend)
        assert report.dispatched == 1
        assert Task.objects.count() == 1

    @pytest.mark.parametrize(
        ("failure", "diagnostic"),
        [({"ok": False, "error": "no_permission"}, "no_permission"), (RuntimeError("private payload"), "RuntimeError")],
    )
    def test_a_failed_reaction_retries_only_the_reaction_after_dispatch(
        self, failure: RawAPIDict | Exception, diagnostic: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        lead = _say("first", "100.0")
        follow = _say("and a detail", "101.0")
        backend = RecordingBackend()
        accepted = {"ok": True}

        with patch.object(backend, "react", side_effect=[accepted, accepted, failure]):
            report = _cycle(backend)

        for row in (lead, follow):
            row.refresh_from_db()
            assert row.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
            assert row.loop_replied_at is not None
            assert row.loop_response_confirmed_at is None
        assert (report.dispatched, report.errors, Task.objects.count()) == (1, 0, 1)
        assert diagnostic in caplog.text
        assert "private payload" not in caplog.text

        with patch.object(backend, "react", return_value={"ok": False, "error": "already_reacted"}) as react:
            retry = run_slack_answer_cycle(
                messaging_resolver=lambda _overlay: backend, now=timezone.now() + timedelta(minutes=2)
            )
            react.assert_called_once_with(channel="D1", ts="100.0", emoji="hammer_and_wrench")
            assert (retry.dispatched, retry.steered, Task.objects.count()) == (0, 0, 1)
            run_slack_answer_cycle(
                messaging_resolver=lambda _overlay: backend, now=timezone.now() + timedelta(minutes=4)
            )
            assert react.call_count == 1
        for row in (lead, follow):
            row.refresh_from_db()
            assert row.loop_response_confirmed_at is not None

    def test_a_failed_reaction_does_not_send_an_accepted_live_turn_again(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        live = Task.objects.get()
        Task.objects.filter(pk=live.pk).update(status=Task.Status.CLAIMED)
        row = _say("and the PRs?", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        client = Mock(unreachable={})
        client.sessions.return_value = [
            {"task": live.pk, "ticket": live.ticket_id, "state": "idle", "steerable": False}
        ]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}

        with _resident_live(client):
            with patch.object(backend, "react", side_effect=[{"ok": True}, {"ok": False, "error": "ratelimited"}]):
                report = _cycle(backend)
            row.refresh_from_db()
            assert (report.steered, report.errors, row.loop_response_confirmed_at) == (1, 0, None)
            retry = run_slack_answer_cycle(
                messaging_resolver=lambda _overlay: backend, now=timezone.now() + timedelta(minutes=2)
            )

        client.follow_up.assert_called_once()
        assert (retry.dispatched, retry.steered, Task.objects.count()) == (0, 0, 1)
        row.refresh_from_db()
        assert row.loop_response_confirmed_at is not None
        assert backend.reactions[-1] == ("D1", "101.0", "hammer_and_wrench")

    def test_a_failed_database_ack_does_not_release_the_accepted_turn(self) -> None:
        row = _say("first", "100.0")
        backend = RecordingBackend()

        with patch.object(PendingChatInjection, "observe_confirmed_loop_reply", side_effect=DatabaseError("locked")):
            report = _cycle(backend)

        row.refresh_from_db()
        assert (report.dispatched, report.errors, row.answer_kind) == (1, 1, PendingChatInjection.AnswerKind.DELEGATED)
        assert row.loop_response_confirmed_at is None
        with patch.object(backend, "react", return_value={"ok": False, "error": "already_reacted"}) as react:
            retry = run_slack_answer_cycle(
                messaging_resolver=lambda _overlay: backend, now=timezone.now() + timedelta(minutes=2)
            )
            react.assert_called_once_with(channel="D1", ts="100.0", emoji="hammer_and_wrench")
        assert (retry.dispatched, retry.steered, Task.objects.count()) == (0, 0, 1)
        row.refresh_from_db()
        assert row.loop_response_confirmed_at is not None


class TestOnlyACoordinatorSessionIsSteered:
    def test_a_live_session_of_another_phase_on_the_conversation_is_never_steered_by_the_route(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        first = Task.objects.get()
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        coding = Task.objects.create(
            ticket=first.ticket, session=first.session, phase="coding", status=Task.Status.CLAIMED
        )
        row = _say("also check this", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        client = Mock(unreachable={})
        client.sessions.return_value = [
            {"task": coding.pk, "ticket": coding.ticket_id, "state": "busy", "steerable": True}
        ]

        with patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=client):
            _cycle(backend)

        client.steer.assert_not_called()
        client.follow_up.assert_not_called()
        assert Task.objects.filter(phase=COORDINATING_PHASE).count() == 2


class TestACoordinatorOpenedOnACardThread:
    """A coordinator a card's answer opened in that card's thread hears the later replies there; a waiting card wins."""

    def _card_with_its_coordinator(self, *, answered: bool) -> DeferredQuestion:
        card = DeferredQuestion.record("Start the export fix?", card=OWNER_DECISION["card"])
        assert card.mark_mirrored(channel="D1", slack_ts="100.0")
        ticket = Ticket.objects.create(overlay="", short_description="Refine the start proposal")
        ThreadBinding.bind(ticket=ticket, channel="D1", thread_ts="100.0")
        TaskFactory(ticket=ticket, phase=COORDINATING_PHASE, status=Task.Status.COMPLETED)
        if answered:
            assert card.apply_answer("refine", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        return card

    def test_his_reply_after_the_card_was_answered_reaches_the_coordinator(self) -> None:
        self._card_with_its_coordinator(answered=True)
        backend = RecordingBackend()
        row = _say("yes, apply this description", "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}

        with patch(
            "teatree.loop.slack_answer.session_routing.LiveClient",
            return_value=Mock(unreachable={}, sessions=Mock(return_value=[])),
        ):
            report = _cycle(backend)

        assert report.dispatched == 1
        assert backend.replies == []
        resumed = Task.objects.filter(phase=COORDINATING_PHASE).order_by("-pk").first()
        assert resumed is not None
        assert resumed.status == Task.Status.PENDING
        assert "yes, apply this description" in resumed.execution_reason

    def test_a_card_still_waiting_in_that_thread_takes_his_answer(self) -> None:
        card = self._card_with_its_coordinator(answered=False)
        backend = RecordingBackend()
        label = OWNER_DECISION["card"].options[0].label
        row = _say(label, "101.0", thread="100.0")
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}

        _cycle(backend)

        card.refresh_from_db()
        assert card.answer_text == label
        assert Task.objects.filter(phase=COORDINATING_PHASE, status=Task.Status.PENDING).count() == 0


class TestAnAdminMessageIsNotHeldBehindAKeeperTaskThatHoldsNoConversation:
    def _parked_keeper(self) -> Task:
        keeper = keep_the_coordinator("")
        assert keeper is not None
        Task.objects.filter(pk=keeper.pk).update(not_before=timezone.now() + timedelta(hours=1))
        TaskAttempt.objects.create(task=keeper, exit_code=0, error=f"{LIMIT_PARKED_PREFIX}usage window")
        return keeper

    def test_the_waiting_message_takes_the_seat_and_the_cycle_counts_it_dispatched_not_held(self) -> None:
        register_slack_person(OWNER_SLACK_ID, superuser=True)
        keeper = self._parked_keeper()
        _say("are you there?", f"{time.time():.6f}")

        report = _cycle(RecordingBackend())

        keeper.refresh_from_db()
        assert keeper.status == Task.Status.FAILED
        assert cancel_source(keeper) == "system"
        assert (report.held, report.dispatched) == (0, 1)

    def test_a_keeper_a_worker_already_claimed_still_holds_the_seat(self) -> None:
        keeper = self._parked_keeper()
        Task.objects.filter(pk=keeper.pk).update(status=Task.Status.CLAIMED, claimed_at=timezone.now())

        assert must_wait_for_the_session(_unit_of(_say("hello", f"{time.time():.6f}")))

    def test_a_conversation_task_parked_on_a_usage_window_is_never_retired(self) -> None:
        _say("first", "100.0")
        _cycle(RecordingBackend())
        [conversation] = Task.objects.filter(phase=ROUTED_PHASE)
        TaskAttempt.objects.create(task=conversation, exit_code=0, error=f"{LIMIT_PARKED_PREFIX}usage window")
        _unclaimed_for_two_hours(conversation)

        assert must_wait_for_the_session(_unit_of(_say("second", "101.0")))
        conversation.refresh_from_db()
        assert conversation.status != Task.Status.FAILED


class TestAMessageIsNotCountedDeliveredByAnEarlierTurnThatEnded:
    def _command(self, task: Task, ts: str, *, ended: bool) -> SessionCommand:
        return SessionCommand.objects.create(
            command_id=slack_command_id("", "D1", ts),
            ticket=task.ticket,
            task=task,
            text="and the deploy?",
            outcome="accepted_new_turn",
            turn_ended_at=timezone.now() if ended else None,
        )

    def test_an_admin_message_whose_command_turn_ended_reaches_the_idle_resident_as_a_new_turn(self) -> None:
        earlier = _conversation_opened_at("100.0")
        Task.objects.filter(pk=earlier.pk).update(status=Task.Status.COMPLETED)
        row = _say("and the deploy?", "200.0")
        command = self._command(earlier, "200.0", ended=True)
        resident = _claimed_resident("300.0")
        client = _live_client(resident, "idle")

        with _resident_live(client):
            report = _cycle(RecordingBackend())

        command.refresh_from_db()
        row.refresh_from_db()
        assert client.follow_up.call_count == 1
        assert client.follow_up.call_args.kwargs["command_id"] == command.command_id
        assert (command.task_id, command.turn_ended_at, command.outcome) == (resident.pk, None, "accepted_new_turn")
        assert (report.steered, report.already_delivered) == (1, 0)

    def test_a_message_sent_again_to_a_resident_that_claimed_after_it_was_first_taken_is_that_residents_own(
        self,
    ) -> None:
        earlier = _conversation_opened_at("100.0")
        Task.objects.filter(pk=earlier.pk).update(status=Task.Status.COMPLETED)
        _say("and the deploy?", "200.0")
        command = self._command(earlier, "200.0", ended=True)
        SessionCommand.objects.filter(pk=command.pk).update(created_at=timezone.now() - timedelta(hours=1))
        resident = _claimed_resident("300.0")
        Task.objects.filter(pk=resident.pk).update(claimed_at=timezone.now() - timedelta(minutes=5))
        client = _live_client(resident, "idle")

        with _resident_live(client):
            _cycle(RecordingBackend())

        tasks = Task.objects.filter(pk=resident.pk)
        assert client.follow_up.call_count == 1
        assert not SessionCommand.lost_turns(tasks).exists()
        assert command.pk in SessionCommand.of_the_ending_turn(tasks.get())

    def test_a_message_another_session_had_open_is_sent_to_the_session_taking_it_now(self) -> None:
        earlier = _claimed_resident("100.0")
        _say("and the deploy?", "200.0")
        self._command(earlier, "200.0", ended=False)
        resident = _claimed_resident("300.0")
        client = _live_client(resident, "idle")

        with _resident_live(client):
            _cycle(RecordingBackend())

        assert client.follow_up.call_count == 1

    def test_a_message_still_in_the_taking_sessions_open_turn_is_counted_delivered_and_not_sent_again(self) -> None:
        resident = _claimed_resident("300.0")
        _say("and the deploy?", "200.0")
        self._command(resident, "200.0", ended=False)
        client = _live_client(resident, "idle")

        with _resident_live(client):
            report = _cycle(RecordingBackend())

        assert client.follow_up.call_count == 0
        assert (report.steered, report.already_delivered) == (1, 1)
