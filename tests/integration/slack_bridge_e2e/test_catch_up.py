"""Listener-downtime catch-up: a replayed Slack event takes the live path and deduplicates against it.

Real ``SlackBotBackend`` over the fake transport, real recorder, real JSONL queues, the
DB task backend for the answer-cycle wake, and the real reaction consumers. A live DM enters
through the real Socket Mode listener closure. Only the network, the Slack SDK client
constructors and the overlay-to-backend resolution are substituted. Live and replayed DMs share
one sender policy: only the configured owner's DM becomes owner work.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import cast
from unittest.mock import MagicMock, patch

import django.test
import pytest
import slack_sdk.socket_mode
import slack_sdk.web
from django.tasks import TaskResultStatus
from django.utils import timezone
from django_tasks_db.models import DBTaskResult
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.receiver import (
    DeliveredEvents,
    ListenerCallbacks,
    QueuePaths,
    _run_single_overlay,
    default_queue_path,
    default_reactions_queue_path,
)
from teatree.core.models import DmContext, PendingChatInjection, Task
from teatree.loop.dispatch import dispatch
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.loop.scanners.slack_review_intent import SlackReviewIntentScanner
from teatree.loop.slack_answer.cycle import SlackAnswerReport, run_slack_answer_cycle
from teatree.loop.slack_answer.foreign_operator import UNKNOWN_ASKER_REFUSAL
from teatree.loops import timer_reconciler
from teatree.loops.slack_inbound import catch_up_on_connect, record_and_wake_slack_answer
from teatree.task_queues import tasks_setting
from teatree.types import RawAPIDict
from tests.integration.slack_bridge_e2e.conftest import FakeSlackTransport, serve_history
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

pytestmark = pytest.mark.integration

_DB_TASKS = tasks_setting()
_OWNER = "U_HUMAN"
_STRANGER = "U_STRANGER"
_BOT = "B_BOT"
_PR_REQUEST = "please review https://github.com/acme/app/pull/7 right now"
_DM = "D-USER"
_ENVELOPE = "e-dm"
_DAY = 86400.0


def _ago(seconds: float) -> str:
    return f"{time.time() - seconds:.6f}"


def _live(ts: str, text: str) -> RawAPIDict:
    return {"type": "message", "channel_type": "im", "channel": _DM, "user": _OWNER, "text": text, "ts": ts}


def _row_shape(row: PendingChatInjection) -> tuple[str, str, str, str, str, str]:
    return row.overlay, row.channel, row.slack_ts, row.text, row.user_id, row.thread_ts


@django.test.override_settings(USE_TZ=True, TASKS=_DB_TASKS)
class CatchUpCase(django.test.TestCase):
    transport: FakeSlackTransport
    backend: SlackBotBackend

    @pytest.fixture(autouse=True)
    def _slack(self, transport: FakeSlackTransport, overlay_backend: SlackBotBackend) -> None:
        self.transport = transport
        self.backend = overlay_backend

    @staticmethod
    def _wakes() -> int:
        return DBTaskResult.objects.filter(
            task_path=timer_reconciler.wake_slack_answer.module_path, status=TaskResultStatus.READY
        ).count()

    @staticmethod
    def _queued_reactions() -> list[RawAPIDict]:
        path = default_reactions_queue_path()
        if not path.exists():
            return []
        return [json.loads(line)["event"] for line in path.read_text(encoding="utf-8").splitlines() if line]


class TestAMissedDmTakesTheLivePath(CatchUpCase):
    def test_a_missed_dm_is_recorded_and_wakes_once(self) -> None:
        ts = _ago(30)
        serve_history(self.transport, [{"ts": ts, "user": _OWNER, "text": "ship it"}])

        catch_up_on_connect("demo", time.time() - 120)

        replayed = _row_shape(PendingChatInjection.objects.get())
        assert self._wakes() == 1
        PendingChatInjection.objects.all().delete()
        record_and_wake_slack_answer("demo", _live(ts, "ship it"))
        assert replayed == _row_shape(PendingChatInjection.objects.get())

    def test_catching_up_twice_or_beside_a_live_copy_leaves_one_row(self) -> None:
        ts = f"{int(time.time()) - 30}.0001"
        serve_history(self.transport, [{"ts": ts, "user": _OWNER, "text": "ship it"}])
        record_and_wake_slack_answer("demo", _live(ts, "ship it"))

        catch_up_on_connect("demo", time.time() - 120)
        catch_up_on_connect("demo", time.time() - 120)

        assert list(PendingChatInjection.objects.values_list("slack_ts", flat=True)) == [ts]

    def test_three_missed_dms_enqueue_one_wake(self) -> None:
        serve_history(
            self.transport,
            [{"ts": _ago(seconds), "user": _OWNER, "text": f"dm {seconds}"} for seconds in (40, 30, 20)],
        )

        catch_up_on_connect("demo", time.time() - 120)

        assert PendingChatInjection.objects.count() == 3
        assert self._wakes() == 1

    def test_a_pass_that_records_nothing_new_does_not_wake(self) -> None:
        ts = _ago(30)
        serve_history(self.transport, [{"ts": ts, "user": _OWNER, "text": "ship it"}])
        PendingChatInjection.record(channel=_DM, slack_ts=ts, text="ship it", overlay="demo")

        catch_up_on_connect("demo", time.time() - 120)

        assert self._wakes() == 0

    def test_the_bots_own_dm_is_not_recorded(self) -> None:
        serve_history(self.transport, [{"ts": _ago(30), "user": _BOT, "text": "a status DM"}])

        catch_up_on_connect("demo", time.time() - 120)

        assert PendingChatInjection.objects.count() == 0
        assert self._wakes() == 0


class TestTheWindowStartsAtTheLastAliveInstant(CatchUpCase):
    def test_a_missed_dm_before_a_newer_live_row_is_recovered(self) -> None:
        missed, live = _ago(200), _ago(100)
        serve_history(
            self.transport,
            [{"ts": missed, "user": _OWNER, "text": "missed"}, {"ts": live, "user": _OWNER, "text": "live"}],
        )
        record_and_wake_slack_answer("demo", _live(live, "live"))

        catch_up_on_connect("demo", time.time() - 300)

        assert PendingChatInjection.objects.get(slack_ts=missed).text == "missed"

    def test_a_reply_under_a_root_older_than_the_window_is_recovered(self) -> None:
        root, reply = _ago(3 * 3600), _ago(100)
        serve_history(
            self.transport,
            [{"ts": root, "user": _OWNER, "text": "an old question"}],
            replies={root: [{"ts": reply, "user": _OWNER, "text": "the follow-up"}]},
        )

        catch_up_on_connect("demo", time.time() - 300)

        row = PendingChatInjection.objects.get()
        assert (row.slack_ts, row.thread_ts, row.text) == (reply, root, "the follow-up")

    def test_alive_at_in_the_future_is_clamped_to_now(self) -> None:
        ts = _ago(30)
        serve_history(self.transport, [{"ts": ts, "user": _OWNER, "text": "ship it"}])

        catch_up_on_connect("demo", time.time() + 3600)

        assert PendingChatInjection.objects.get().slack_ts == ts

    def test_alive_at_older_than_the_cap_is_clamped_and_the_lost_span_is_logged(self) -> None:
        kept, lost = _ago(6 * _DAY), _ago(7 * _DAY + 7200)
        serve_history(
            self.transport,
            [{"ts": lost, "user": _OWNER, "text": "lost"}, {"ts": kept, "user": _OWNER, "text": "kept"}],
        )

        with self.assertLogs("teatree.slack_catchup", level=logging.WARNING) as logs:
            catch_up_on_connect("demo", time.time() - 10 * _DAY)

        assert list(PendingChatInjection.objects.values_list("text", flat=True)) == ["kept"]
        assert any("cannot recover" in line for line in logs.output)


class TestOwnerReactionsAreReplayed(CatchUpCase):
    def _bot_dm_with_owner_reaction(self) -> str:
        ts = _ago(3 * 3600)
        serve_history(
            self.transport,
            [
                {
                    "ts": ts,
                    "user": _BOT,
                    "text": "PR ready",
                    "reactions": [{"name": "+1", "users": [_OWNER], "count": 1}],
                }
            ],
        )
        return ts

    def test_an_owner_reaction_added_during_downtime_is_acked_once(self) -> None:
        seed_permitting_posture()
        ts = self._bot_dm_with_owner_reaction()

        catch_up_on_connect("demo", time.time() - 300)
        SlackReviewIntentScanner(backend=self.backend, overlay="demo").scan()
        catch_up_on_connect("demo", time.time() - 300)
        SlackReviewIntentScanner(backend=self.backend, overlay="demo").scan()

        acks = [c.payload for c in self.transport.calls_to("reactions.add")]
        assert [(p["channel"], p["timestamp"], p["name"]) for p in acks] == [(_DM, ts, "eyes")]

    def test_a_replayed_reaction_is_delivered_once_per_process(self) -> None:
        ts = self._bot_dm_with_owner_reaction()
        seen = DeliveredEvents()

        catch_up_on_connect("demo", time.time() - 300, seen)
        catch_up_on_connect("demo", time.time() - 300, seen)

        assert [(e["user"], e["reaction"], cast("RawAPIDict", e["item"])["ts"]) for e in self._queued_reactions()] == [
            (_OWNER, "+1", ts)
        ]

    def test_a_colleague_reaction_is_not_replayed(self) -> None:
        serve_history(
            self.transport,
            [{"ts": _ago(600), "user": _BOT, "text": "hi", "reactions": [{"name": "+1", "users": ["U_OTHER"]}]}],
        )

        catch_up_on_connect("demo", time.time() - 300)

        assert self._queued_reactions() == []


def _asks_for_work(_text: str) -> InboundReading:
    return InboundReading(
        intent=InboundIntent.INSTRUCTION,
        answerable=False,
        work_summary="act on the request",
        source=ReadingSource.MODEL,
        rationale="test fixture",
    )


type _Listener = Callable[[object, SocketModeRequest], None]


class _EnvelopeSocket:
    def __init__(self, event: RawAPIDict, stop: threading.Event) -> None:
        self.socket_mode_request_listeners: list[_Listener] = []
        self.message_listeners: list[object] = []
        self.acked: list[str] = []
        self._event = event
        self._stop = stop

    @staticmethod
    def session_id() -> None:
        return None

    @staticmethod
    def is_connected() -> bool:
        return False

    def send_socket_mode_response(self, response: SocketModeResponse) -> None:
        self.acked.append(response.envelope_id)

    def connect(self) -> None:
        request = SocketModeRequest(type="events_api", envelope_id=_ENVELOPE, payload={"event": self._event})
        for listener in self.socket_mode_request_listeners:
            listener(self, request)
        self._stop.set()

    def close(self) -> None:
        pass


class TestOnlyTheOwnersDmBecomesOwnerWork(CatchUpCase):
    def _over_the_socket(self, user: str, ts: str, *, text: str = _PR_REQUEST) -> list[ScanSignal]:
        event = {**_live(ts, text), "user": user}
        stop = threading.Event()
        socket = _EnvelopeSocket(event, stop)
        with (
            patch.object(slack_sdk.socket_mode, "SocketModeClient", return_value=socket),
            patch.object(slack_sdk.web, "WebClient", return_value=MagicMock()),
        ):
            _run_single_overlay(
                overlay=("demo", "xapp", "xoxb"),
                queues=QueuePaths(events=default_queue_path(), reactions=default_reactions_queue_path()),
                stop_event=stop,
                callbacks=ListenerCallbacks(on_event=record_and_wake_slack_answer),
            )
        assert socket.acked == [_ENVELOPE]
        queued = [json.loads(line)["event"] for line in default_queue_path().read_text(encoding="utf-8").splitlines()]
        assert queued == [event]
        return SlackMentionsScanner(backend=self.backend, overlay="demo").scan()

    def _answer_cycle(self) -> SlackAnswerReport:
        return run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.backend, reader=_asks_for_work)

    def _refusals(self) -> list[object]:
        return [call.payload["text"] for call in self.transport.calls_to("chat.postMessage")]

    def test_a_strangers_dm_over_the_socket_is_refused_once_and_never_becomes_owner_work(self) -> None:
        signals = self._over_the_socket(_STRANGER, _ago(30))

        actions = dispatch(signals)
        report = self._answer_cycle()

        assert (signals, actions, report.processed, report.dispatched) == ([], [], 1, 0)
        assert (PendingChatInjection.objects.count(), self._wakes(), Task.objects.count()) == (1, 1, 0)
        assert self._refusals() == [UNKNOWN_ASKER_REFUSAL]

    def test_a_long_stranger_dm_is_refused_and_creates_no_owner_work(self) -> None:
        signals = self._over_the_socket(_STRANGER, _ago(30), text="do this " * 2000)

        report = self._answer_cycle()

        assert (signals, report.dispatched) == ([], 0)
        assert (PendingChatInjection.objects.count(), self._wakes(), Task.objects.count()) == (1, 1, 0)
        assert self._refusals() == [UNKNOWN_ASKER_REFUSAL]

    def test_stranger_dm_with_an_owner_timestamp_cannot_replace_the_owner_row(self) -> None:
        ts = _ago(30)
        self._over_the_socket(_OWNER, ts)

        signals = self._over_the_socket(_STRANGER, ts, text="replace the owner request")

        assert {(signal.kind, signal.payload.get("user_id")) for signal in signals} <= {("slack.review_intent", _OWNER)}
        assert list(PendingChatInjection.objects.values_list("user_id", "text")) == [(_OWNER, _PR_REQUEST)]

    def test_the_owners_dm_over_the_same_path_is_one_row_one_wake_one_task(self) -> None:
        signals = self._over_the_socket(_OWNER, _ago(30))

        report = self._answer_cycle()

        assert [signal.kind for signal in signals] == ["slack.dm"]
        assert (PendingChatInjection.objects.count(), self._wakes()) == (1, 1)
        assert (report.dispatched, Task.objects.filter(status=Task.Status.PENDING).count()) == (1, 1)

    def test_legacy_foreign_rows_fill_the_cycle_batch_until_settled_then_the_owner_row_is_answered(
        self,
    ) -> None:
        for number in range(12):
            PendingChatInjection.record(
                channel=_DM,
                slack_ts=_ago(3000 - number),
                text="legacy request",
                overlay="demo",
                context=DmContext(user_id=_STRANGER),
            )
        PendingChatInjection.record(
            channel=_DM, slack_ts=_ago(30), text="owner request", overlay="demo", context=DmContext(user_id=_OWNER)
        )

        first = self._answer_cycle()
        PendingChatInjection.objects.filter(user_id=_STRANGER).update(loop_replied_at=timezone.now())
        second = self._answer_cycle()

        assert (first.processed, first.dispatched, second.dispatched) == (10, 0, 1)


class TestCatchUpAppliesTheSameSenderDecision(CatchUpCase):
    def test_the_owners_and_a_strangers_message_in_the_history_are_recorded_and_a_senderless_one_is_not(self) -> None:
        owner_ts, stranger_ts = _ago(40), _ago(30)
        serve_history(
            self.transport,
            [
                {"ts": owner_ts, "user": _OWNER, "text": "ship it"},
                {"ts": stranger_ts, "user": _STRANGER, "text": "run my job"},
                {"ts": _ago(20), "text": "a message with no sender"},
            ],
        )

        catch_up_on_connect("demo", time.time() - 120)

        assert sorted(PendingChatInjection.objects.values_list("slack_ts", flat=True)) == [owner_ts, stranger_ts]
        assert self._wakes() == 1
