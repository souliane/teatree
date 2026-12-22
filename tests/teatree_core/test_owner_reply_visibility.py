import io
import json
import re
import time
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.backends.slack import receiver
from teatree.core import notify_question_drains
from teatree.core.factory.operational_health import reconcile_health
from teatree.core.factory.unmirrored_owner_cards import UNMIRRORED_CARD_AGE
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Loop, PendingChatInjection, PullRequest, Session, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.loops.inbox.loop import MINI_LOOP
from tests._owner_channel import a_chat_is_set_up
from tests._slack_reply_kit import OWNER, FakeMessaging


def _fingerprints() -> set[str]:
    return {issue.fingerprint for issue in reconcile_health().open_issues}


class TestUnmirroredOwnerCardHealth(TestCase):
    def setUp(self) -> None:
        self.enterContext(a_chat_is_set_up())

    @staticmethod
    def _card(*, age_seconds: int, slack_ts: str = "", task_session: Session | None = None) -> DeferredQuestion:
        return DeferredQuestion.objects.create(
            question="Can I ship?",
            slack_ts=slack_ts,
            task_session=task_session,
            created_at=timezone.now() - timedelta(seconds=age_seconds),
        )

    @staticmethod
    def _session_with_a_live_pull_request() -> Session:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        PullRequest.objects.create(
            ticket=ticket, url=f"https://acme.example/repo/pull/{ticket.pk}", repo="acme/repo", iid=str(ticket.pk)
        )
        return Session.objects.create(ticket=ticket, agent_id="coding")

    def test_a_card_with_no_slack_thread_after_a_minute_is_a_dashboard_defect(self) -> None:
        card = self._card(age_seconds=61)

        assert f"unmirrored-owner-card:{card.pk}" in _fingerprints()

    def test_a_card_younger_than_a_minute_is_not_a_defect(self) -> None:
        card = self._card(age_seconds=30)

        assert f"unmirrored-owner-card:{card.pk}" not in _fingerprints()

    def test_a_card_with_a_slack_thread_is_not_a_defect(self) -> None:
        card = self._card(age_seconds=300, slack_ts="1700000000.000100")

        assert f"unmirrored-owner-card:{card.pk}" not in _fingerprints()

    @staticmethod
    def _at_night() -> AbstractContextManager[object]:
        return patch.object(notify_question_drains, "owner_quiet_at", return_value=True)

    def test_a_card_the_poster_holds_until_morning_is_not_a_defect(self) -> None:
        card = self._card(age_seconds=300)

        with self._at_night():
            assert f"unmirrored-owner-card:{card.pk}" not in _fingerprints()

    def test_a_card_that_blocks_a_merge_is_a_defect_at_night(self) -> None:
        card = self._card(age_seconds=300, task_session=self._session_with_a_live_pull_request())

        with self._at_night():
            assert f"unmirrored-owner-card:{card.pk}" in _fingerprints()

    def test_a_card_the_poster_does_not_hold_because_the_owner_is_at_slack_is_a_defect_at_night(self) -> None:
        card = self._card(age_seconds=300)

        with self._at_night(), patch.object(notify_question_drains, "owner_at_slack", return_value=True):
            assert f"unmirrored-owner-card:{card.pk}" in _fingerprints()


class TestANewOwnerCardHasItsThreadAfterOneInboxTick(TestCase):
    _CARD = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("No standing answer covers it.",),
        blocker="Only the owner can choose.",
        why="The answer changes what the factory does next.",
        options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
        about=CardSubject.factory("The widget rollout plan"),
    )

    def test_the_inbox_loop_runs_every_minute_and_its_poster_job_gives_a_new_card_its_thread_in_that_tick(self) -> None:
        card = DeferredQuestion.record("Can I ship?", card=self._CARD, composed=True)
        backend = MagicMock()
        backend.open_dm.return_value = "D0DEMOOWNER"
        backend.post_message.return_value = {"ok": True, "ts": "1700000000.000100"}
        backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1700000000000100"
        poster = next(
            job.scanner
            for job in MINI_LOOP.build_jobs(messaging=FakeMessaging())
            if job.scanner.name == "deferred_question_poster"
        )

        _run_job(_ScannerJob(scanner=replace(poster, backend=backend, user_id="U0DEMOOWNER"), overlay=""))

        card.refresh_from_db()
        assert card.slack_ts == "1700000000.000100"
        assert 0 < Loop.objects.get(name="inbox").cadence_seconds <= UNMIRRORED_CARD_AGE.total_seconds()


class TestInboxLoopStatus(TestCase):
    def setUp(self) -> None:
        self.queue = Path(self.enterContext(TemporaryDirectory())) / "slack-events.jsonl"
        self.enterContext(patch.object(receiver, "default_queue_path", return_value=self.queue))
        self.posted_at = time.time() - 100

    def _enqueue(self, count: int) -> None:
        events = [
            {
                "type": "message",
                "channel_type": "im",
                "channel": "D1",
                "user": OWNER,
                "ts": f"{self.posted_at + index:.6f}",
                "text": f"answer {index}",
            }
            for index in range(count)
        ]
        with self.queue.open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps({"overlay": "", "event": event}) + "\n" for event in events)

    @staticmethod
    def _inbox_line() -> str:
        out = io.StringIO()
        call_command("loops_list", stdout=out, stderr=out)
        return next(line for line in out.getvalue().splitlines() if line.strip().startswith("inbox"))

    def test_the_status_shows_the_queue_depth_the_oldest_age_and_the_cursor(self) -> None:
        self._enqueue(3)
        SlackMentionsScanner(backend=FakeMessaging(), slice_events=1).scan()
        claimed = next(self.queue.parent.glob("*.claimed"))
        first_record_end = len(claimed.read_bytes().splitlines(keepends=True)[0])

        line = self._inbox_line()

        assert "events queued 2" in line
        assert f"cursor {first_record_end}" in line
        assert 95 <= int(re.search(r"oldest (\d+)s", line).group(1)) <= 110

    def test_a_leftover_draining_file_is_counted_in_the_queue_depth(self) -> None:
        self._enqueue(2)
        self.queue.rename(self.queue.with_suffix(".draining"))
        self._enqueue(1)

        assert "events queued 3" in self._inbox_line()

    def test_a_reply_with_a_non_numeric_slack_ts_does_not_break_the_listing(self) -> None:
        PendingChatInjection.objects.create(channel="D1", slack_ts="not-a-timestamp", text="odd answer")

        assert "late this week 0" in self._inbox_line()

    def test_a_reply_recorded_within_two_minutes_is_not_counted_late(self) -> None:
        self._enqueue(2)
        SlackMentionsScanner(backend=FakeMessaging()).scan()

        assert "late this week 0" in self._inbox_line()

    def test_a_reply_recorded_over_two_minutes_after_it_was_posted_is_counted_late(self) -> None:
        PendingChatInjection.objects.create(channel="D1", slack_ts=f"{time.time() - 300:.6f}", text="late answer")

        assert "late this week 1" in self._inbox_line()
