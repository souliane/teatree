import json
import time
from contextlib import AbstractContextManager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.pubsub import PubsubSubscription
from teatree.backends.slack import queue_slice, receiver
from teatree.core import notify_targets
from teatree.core.models import PendingChatInjection
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_grant import OwnerGrant
from teatree.loop.domain_jobs import _run_job, jobs_for_domain
from teatree.loop.job_identity import Domain, _ScannerJob
from teatree.loop.scanners.base import PartialScanError
from teatree.loop.scanners.gitlab_events import GitLabEventsScanner
from teatree.loop.scanners.scan_deadline import scanner_deadline
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.loops import slack_inbound
from teatree.loops.inbox.loop import MINI_LOOP
from teatree.types import RawAPIDict
from teatree.utils.throttled_log import reset_throttle
from tests._slack_reply_kit import OWNER, FakeMessaging
from tests.teatree_backends._fake_pubsub import FakeTokenSource

_EVENTS = 200
_SLICE = 5


class DeadlineReachedError(BaseException):
    """A deadline is not an Exception: no handler in the scanner may catch it."""


def _reply(index: int) -> RawAPIDict:
    return {
        "type": "message",
        "channel_type": "im",
        "channel": "D1",
        "user": OWNER,
        "ts": f"1700000000.{index:06d}",
        "text": f"answer {index}",
    }


class TestOwnerReplyDrain(TestCase):
    def setUp(self) -> None:
        reset_throttle()
        self.addCleanup(reset_throttle)
        self.queue = Path(self.enterContext(TemporaryDirectory())) / "slack-events.jsonl"
        self.inbox = self.queue.with_name("slack-events.demo.jsonl")
        self.enterContext(patch.object(receiver, "default_queue_path", return_value=self.queue))
        forge_pull = GitLabEventsScanner(
            subscription="projects/demo/subscriptions/events", token_source=FakeTokenSource()
        )
        self.enterContext(
            patch("teatree.loop.global_scanner_factories._gitlab_events_scanner", return_value=forge_pull)
        )
        self.wake = MagicMock()

    def _enqueue(self, count: int) -> None:
        with self.queue.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps({"overlay": "demo", "event": _reply(i)}) + "\n" for i in range(count))

    def _tick(self, backend: FakeMessaging | None = None, *, slice_events: int = _SLICE) -> None:
        scanner = SlackMentionsScanner(
            backend=backend or FakeMessaging(), overlay="demo", slice_events=slice_events, wake=self.wake
        )
        scanner.scan()

    @staticmethod
    def _stopped_before_the_nth_record(nth: int) -> AbstractContextManager[object]:
        original = SlackDmRecorder.record_events
        calls = {"count": 0}

        def record_events(*args: object, **kwargs: object) -> int:
            calls["count"] += 1
            if calls["count"] == nth:
                raise DeadlineReachedError
            return original(*args, **kwargs)

        return patch.object(SlackDmRecorder, "record_events", record_events)

    def _recorded(self) -> list[str]:
        return list(PendingChatInjection.objects.order_by("id").values_list("slack_ts", flat=True))

    @staticmethod
    def _stopped_at_every_nth_cursor_write(every: int) -> AbstractContextManager[object]:
        original = queue_slice.SlicedQueue.advance
        calls = {"count": 0}

        def advance(*args: object, **kwargs: object) -> None:
            calls["count"] += 1
            original(*args, **kwargs)
            if calls["count"] % every == 0:
                raise DeadlineReachedError

        return patch.object(queue_slice.SlicedQueue, "advance", advance)

    def test_a_tick_takes_one_slice_and_forty_ticks_record_two_hundred_replies_in_order(self) -> None:
        self._enqueue(_EVENTS)

        for tick in range(1, _EVENTS // _SLICE + 1):
            self._tick()
            assert len(self._recorded()) == tick * _SLICE

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(_EVENTS)]
        assert not self.queue.exists()
        assert {path.suffix for path in self.queue.parent.iterdir()} <= {".lock"}

    def test_a_tick_stopped_after_every_record_still_records_each_reply_once_in_order(self) -> None:
        self._enqueue(_EVENTS)

        with self._stopped_at_every_nth_cursor_write(1):
            for _ in range(_EVENTS):
                try:
                    self._tick()
                except DeadlineReachedError:
                    continue

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(_EVENTS)]

    def test_a_tick_stopped_after_the_third_record_continues_at_the_fourth(self) -> None:
        self._enqueue(10)

        with self._stopped_at_every_nth_cursor_write(3), pytest.raises(DeadlineReachedError):
            self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(3)]
        claimed = next(self.queue.parent.glob("*.claimed"))
        third_line_end = sum(len(line) for line in claimed.read_bytes().splitlines(keepends=True)[:3])
        assert json.loads(self.inbox.with_suffix(".cursor").read_text())["offset"] == third_line_end

        self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(8)]

    def test_a_tick_stopped_before_a_record_is_committed_leaves_it_for_the_next_tick(self) -> None:
        self._enqueue(10)

        with self._stopped_before_the_nth_record(2), pytest.raises(DeadlineReachedError):
            self._tick()
        assert self._recorded() == ["1700000000.000000"]
        self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(6)]

    def test_a_full_slice_of_events_the_scanner_drops_does_not_hold_back_the_owner_reply_behind_it(self) -> None:
        strangers = [{**_reply(i), "type": "app_mention", "user": "U_STRANGER"} for i in range(_SLICE)]
        owner_reply = _reply(_SLICE)
        with self.queue.open("a", encoding="utf-8") as stream:
            stream.writelines(
                json.dumps({"overlay": "demo", "event": event}) + "\n" for event in [*strangers, owner_reply]
            )

        self._tick()
        self._tick()

        assert self._recorded() == [owner_reply["ts"]]

    def test_a_cursor_left_by_an_earlier_claim_does_not_skip_a_later_one(self) -> None:
        self._enqueue(6)
        with self._stopped_at_every_nth_cursor_write(3), pytest.raises(DeadlineReachedError):
            self._tick()
        next(self.queue.parent.glob("*.claimed")).unlink()
        PendingChatInjection.objects.all().delete()
        self._enqueue(4)

        self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(4)]

    def test_a_sibling_overlays_record_waits_in_its_own_queue_for_its_own_scanner(self) -> None:
        sibling = {"overlay": "other", "event": _reply(7)}
        self.queue.write_text(json.dumps(sibling) + "\n", encoding="utf-8")

        self._tick()

        assert self._recorded() == []
        sibling_queue = self.queue.with_name("slack-events.other.jsonl")
        assert [json.loads(line) for line in sibling_queue.read_text(encoding="utf-8").splitlines()] == [sibling]
        assert not self.queue.exists()
        assert queue_slice.SlicedQueue(self.queue).status().depth == 1

    def test_a_second_reader_during_a_slice_takes_nothing(self) -> None:
        self._enqueue(3)

        with queue_slice.SlicedQueue(self.queue).for_overlay("demo").slice(_SLICE):
            self._tick()

        assert self._recorded() == []
        self._tick()
        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(3)]

    def test_a_leftover_draining_file_is_still_drained(self) -> None:
        self._enqueue(3)
        self.queue.rename(self.queue.with_suffix(".draining"))

        self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(3)]
        assert not self.queue.with_suffix(".draining").exists()

    def test_replies_read_while_the_bot_identity_is_unresolved_probe_it_once_and_are_recorded_in_order_once_it_resolves(
        self,
    ) -> None:
        backend = FakeMessaging(identity_resolved=False)
        self._enqueue(3)

        with (
            self.assertLogs("teatree.loop.scanners.slack_dm_recorder", level="WARNING") as logs,
            patch.object(backend, "auth_test", wraps=backend.auth_test) as probe,
        ):
            self._tick(backend)

        assert "bot identity is unresolved" in logs.output[0]
        assert probe.call_count == 1
        assert self._recorded() == []
        assert self.wake.call_count == 0

        backend.identity_resolved = True
        self._tick(backend)

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(3)]
        assert self.wake.call_count == 3

    def test_untagged_followed_thread_replies_wait_out_an_unresolved_identity_and_are_then_recorded(self) -> None:
        under_a_bot_post = {**_reply(0), "channel": "C_ADMIN", "channel_type": "channel", "parent_user_id": "U_BOT"}
        under_a_bot_post["thread_ts"] = "1699999999.000001"
        DeferredQuestion.record("Ship it?", slack_channel="C_ADMIN", slack_ts="1699999999.000002")
        under_a_card = {**under_a_bot_post, "ts": _reply(1)["ts"], "thread_ts": "1699999999.000002"}
        never_followed = {
            **under_a_card,
            "ts": _reply(2)["ts"],
            "thread_ts": "1699999999.000003",
            "parent_user_id": OWNER,
        }
        with self.queue.open("a", encoding="utf-8") as stream:
            stream.writelines(
                json.dumps({"overlay": "demo", "event": event}) + "\n"
                for event in [under_a_bot_post, {**under_a_card, "parent_user_id": OWNER}, never_followed]
            )
        backend = FakeMessaging(identity_resolved=False)

        with patch.object(notify_targets, "admin_card_channel", return_value="C_ADMIN"):
            self._tick(backend)
            assert self._recorded() == []

            backend.identity_resolved = True
            self._tick(backend)

        assert self._recorded() == [_reply(0)["ts"], _reply(1)["ts"]]

    def test_a_rate_capped_slack_read_does_not_delay_the_recorded_replies(self) -> None:
        self._enqueue(3)
        rate_capped = FakeMessaging(mentions_error=RuntimeError("no connect slot free; cap is 12 a minute"))

        with pytest.raises(PartialScanError) as raised:
            self._tick(rate_capped)

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(3)]
        assert [signal.payload["ts"] for signal in raised.value.signals] == self._recorded()
        assert "no connect slot free" in str(raised.value)

    def test_a_reply_recorded_by_a_tick_stopped_before_its_wake_wakes_the_answer_cycle_on_the_next_tick(self) -> None:
        self._enqueue(1)
        self.wake.side_effect = [DeadlineReachedError, None]

        with pytest.raises(DeadlineReachedError):
            self._tick()
        assert self._recorded() == ["1700000000.000000"]
        self._tick()

        assert self.wake.call_count == 2
        assert self._recorded() == ["1700000000.000000"]

    def test_a_replayed_reply_the_answer_cycle_already_answered_wakes_nothing(self) -> None:
        self._enqueue(1)
        self._tick()
        PendingChatInjection.objects.update(loop_replied_at=timezone.now())
        self.wake.reset_mock()
        self._enqueue(1)

        self._tick()

        assert self.wake.call_count == 0
        assert self._recorded() == ["1700000000.000000"]

    def test_a_slice_started_inside_the_deadline_reserve_takes_nothing_and_the_next_tick_takes_it(self) -> None:
        self._enqueue(3)

        with scanner_deadline(time.monotonic() + 1):
            self._tick()

        assert self._recorded() == []
        assert queue_slice.SlicedQueue(self.queue).status().depth == 3

        with scanner_deadline(time.monotonic() + 600):
            self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(3)]

    def test_a_tick_reaching_its_deadline_between_records_stops_there_and_the_next_tick_continues(self) -> None:
        self._enqueue(_SLICE)
        real_clock = time.monotonic
        late = {"seconds": 0.0}
        original = SlackDmRecorder.record_events
        calls = {"count": 0}

        def record_events(*args: object, **kwargs: object) -> int:
            calls["count"] += 1
            recorded = original(*args, **kwargs)
            if calls["count"] == 2:
                late["seconds"] = 100.0
            return recorded

        with (
            patch.object(queue_slice, "monotonic", lambda: real_clock() + late["seconds"]),
            patch.object(SlackDmRecorder, "record_events", record_events),
            scanner_deadline(real_clock() + queue_slice.RECORD_RESERVE_SECONDS + 5),
        ):
            self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(2)]
        assert queue_slice.SlicedQueue(self.queue).status().depth == _SLICE - 2

        with scanner_deadline(real_clock() + 600):
            self._tick()

        assert self._recorded() == [f"1700000000.{i:06d}" for i in range(_SLICE)]

    def test_a_reply_replayed_after_a_stop_before_the_cursor_moved_records_one_grant(self) -> None:
        card = DeferredQuestion.objects.create(question="Ship it?", slack_channel="D1", slack_ts="1700000000.999999")
        order = {**_reply(0), "text": "yes, go ahead", "thread_ts": card.slack_ts}
        self.queue.write_text(json.dumps({"overlay": "demo", "event": order}) + "\n", encoding="utf-8")

        with (
            patch.object(queue_slice.SlicedQueue, "advance", side_effect=DeadlineReachedError),
            pytest.raises(DeadlineReachedError),
        ):
            self._tick()
        self._tick()

        assert self._recorded() == ["1700000000.000000"]
        assert OwnerGrant.objects.count() == 1

    def test_a_rate_capped_forge_pull_finds_every_owner_reply_already_recorded(self) -> None:
        with self.queue.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps({"overlay": "", "event": _reply(i)}) + "\n" for i in range(3))
        recorded_when_the_pull_was_attempted: list[int] = []

        def refuse(*args: object, **kwargs: object) -> list[object]:
            recorded_when_the_pull_was_attempted.append(PendingChatInjection.objects.count())
            msg = "no connect slot free; cap is 12 a minute"
            raise RuntimeError(msg)

        with patch.object(PubsubSubscription, "pull", refuse), patch.object(slack_inbound, "wake_slack_answer"):
            jobs = [
                job
                for job in MINI_LOOP.build_jobs(messaging=FakeMessaging())
                if job.scanner.name in {"slack_mentions", "gitlab_events"}
            ]
            errors = {label: error for label, _, error in map(_run_job, jobs) if error}

        assert recorded_when_the_pull_was_attempted == [3]
        assert errors == {"gitlab_events": "RuntimeError: no connect slot free; cap is 12 a minute"}

    def test_the_owner_card_mirror_runs_on_the_inbox_cadence_between_the_reply_drain_and_the_forge_pull(self) -> None:
        inbox = [job.scanner.name for job in MINI_LOOP.build_jobs(messaging=FakeMessaging())]
        dispatch = [job.scanner.name for job in jobs_for_domain(Domain.DISPATCH)]

        assert inbox.index("slack_mentions") < inbox.index("deferred_question_poster") < inbox.index("gitlab_events")
        assert "deferred_question_poster" not in dispatch

    def test_the_inbox_drain_wakes_the_answer_cycle_for_each_recorded_reply(self) -> None:
        with self.queue.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps({"overlay": "", "event": _reply(i)}) + "\n" for i in range(2))

        with patch.object(slack_inbound, "wake_slack_answer") as answer_cycle:
            drain = next(
                job for job in MINI_LOOP.build_jobs(messaging=FakeMessaging()) if job.scanner.name == "slack_mentions"
            )
            drain.scanner.scan()

        assert answer_cycle.enqueue.call_count == 2

    def test_a_sibling_overlays_drain_inside_this_overlays_slice_still_records_its_reply(self) -> None:
        self.queue.write_text(
            "".join(json.dumps(record) + "\n" for record in [{"overlay": "other", "event": _reply(7)}])
            + "".join(json.dumps({"overlay": "demo", "event": _reply(i)}) + "\n" for i in range(3)),
            encoding="utf-8",
        )
        original = SlackDmRecorder.record_events
        nested = {"ran": False}

        def record_events(recorder: SlackDmRecorder, *args: object, **kwargs: object) -> int:
            if not nested["ran"]:
                nested["ran"] = True
                SlackMentionsScanner(backend=FakeMessaging(), overlay="other", slice_events=_SLICE).scan()
            return original(recorder, *args, **kwargs)

        with patch.object(SlackDmRecorder, "record_events", record_events):
            self._tick()

        assert list(PendingChatInjection.objects.filter(overlay="other").values_list("slack_ts", flat=True)) == [
            "1700000000.000007"
        ]
        assert self._recorded().count("1700000000.000007") == 1

    def test_the_replies_drained_before_a_failed_poll_keep_their_overlay_tag(self) -> None:
        self._enqueue(1)
        scanner = SlackMentionsScanner(
            backend=FakeMessaging(mentions_error=RuntimeError("rate capped")), overlay="demo", slice_events=_SLICE
        )

        _label, signals, error = _run_job(_ScannerJob(scanner=scanner, overlay="demo"))

        assert "rate capped" in error
        assert [signal.payload["overlay"] for signal in signals] == ["demo"]

    def test_a_reply_whose_row_write_failed_is_recorded_by_the_next_tick(self) -> None:
        self._enqueue(1)
        original = PendingChatInjection.record
        calls = {"count": 0}

        def record(*args: object, **kwargs: object) -> PendingChatInjection | None:
            calls["count"] += 1
            if calls["count"] == 1:
                msg = "canceling statement due to lock timeout"
                raise RuntimeError(msg)
            return original(*args, **kwargs)

        with patch.object(PendingChatInjection, "record", record):
            self._tick()
            assert self._recorded() == []
            self._tick()

        assert self._recorded() == ["1700000000.000000"]
