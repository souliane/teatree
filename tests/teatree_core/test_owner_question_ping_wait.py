import contextlib
import datetime as dt
import itertools
import threading
import time
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import TestCase, TransactionTestCase

from teatree.core import notify_question_drains as drains
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import BotPing, DeferredQuestion
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.loop.phases.scan import SCAN_DEADLINE_SECONDS
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from teatree.loop.scanners.question_backlog_nag import QuestionBacklogNagScanner

OWNER = "U0OWNER"
CHANNEL = "D-OWNER"
FIRST_POST_EPOCH = 1_800_000_000
SIBLING_HOLD_SECONDS = 0.3
SLOW_SIBLING_HOLD_SECONDS = 3.5
GIVE_UP_FRAGMENT = "in this process"

CARD = QuestionCard(
    about=CardSubject.factory("The widget rollout plan"),
    decision=AdminDecision.PUBLIC_POST,
    checked=("No standing answer covers it.",),
    blocker="Only the owner can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
)


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = CHANNEL
    stamps = itertools.count(FIRST_POST_EPOCH)
    backend.post_message.side_effect = lambda *_args, **_kwargs: {"ok": True, "ts": f"{next(stamps)}.000000"}
    backend.get_permalink.return_value = f"https://acme.slack.com/archives/{CHANNEL}/p{FIRST_POST_EPOCH}000000"
    return backend


def _backend_holding_its_send(*, entered: threading.Event) -> MagicMock:
    backend = _backend()
    deliver = backend.post_message.side_effect

    def slow_send(*args: object, **kwargs: object) -> object:
        entered.set()
        time.sleep(SIBLING_HOLD_SECONDS)
        return deliver(*args, **kwargs)

    backend.post_message.side_effect = slow_send
    return backend


@contextlib.contextmanager
def _sibling_holding_the_guard(*, seconds: float) -> Iterator[None]:
    held = threading.Event()

    def hold() -> None:
        with drains._QUESTION_PING_THREAD_GUARD:
            held.set()
            time.sleep(seconds)

    sibling = threading.Thread(target=hold)
    sibling.start()
    assert held.wait(timeout=5)
    try:
        yield
    finally:
        sibling.join()


class _GuardHeldByASiblingForever:
    def __init__(self) -> None:
        self.waits: list[float] = []
        self.releases = 0

    def acquire(self, *, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking:
            self.waits.append(timeout)
        return False

    def release(self) -> None:
        self.releases += 1


def _quiet_hours_over() -> contextlib.AbstractContextManager[MagicMock]:
    return patch("teatree.core.notify_question_drains.owner_quiet_at", return_value=False)


class TestAPosterBehindASiblingSenderWaitsForIt(TestCase):
    def setUp(self) -> None:
        self.enterContext(_quiet_hours_over())
        self.backend = _backend()
        self.waiting = DeferredQuestion.record("Should I merge the widget change?", card=CARD, composed=True)

    def test_the_question_is_mirrored_once_the_sibling_lets_go(self) -> None:
        with _sibling_holding_the_guard(seconds=SIBLING_HOLD_SECONDS):
            mirrored, total = drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        ping = BotPing.objects.get(idempotency_key=f"mirror-deferred-question:{self.waiting.stable_notify_ref}")
        self.waiting.refresh_from_db()
        assert (mirrored, total) == (1, 1)
        assert ping.status == BotPing.Status.SENT
        assert ping.posted_ts
        assert self.waiting.slack_ts == ping.posted_ts

    def test_a_sibling_hold_of_several_seconds_still_ends_with_the_question_mirrored(self) -> None:
        with _sibling_holding_the_guard(seconds=SLOW_SIBLING_HOLD_SECONDS):
            outcome = drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        self.waiting.refresh_from_db()
        assert outcome == (1, 1)
        assert self.waiting.slack_ts

    def test_a_sibling_that_outlasts_the_wait_leaves_the_question_for_the_next_pass_and_says_so(self) -> None:
        sibling = _GuardHeldByASiblingForever()
        with (
            patch.object(drains, "_QUESTION_PING_THREAD_GUARD", sibling),
            self.assertLogs(level="INFO") as logs,
        ):
            outcome = drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        self.waiting.refresh_from_db()
        gave_up = [record for record in logs.records if GIVE_UP_FRAGMENT in record.getMessage()]
        assert outcome == (0, 1)
        assert len(sibling.waits) == 1
        assert 0 < sibling.waits[0] < SCAN_DEADLINE_SECONDS / 2
        assert sibling.releases == 0
        assert not self.waiting.slack_ts
        self.backend.post_message.assert_not_called()
        assert len(gave_up) == 1
        assert gave_up[0].levelname == "INFO"
        assert "next pass" in gave_up[0].getMessage()


class TestThePosterAndTheNagRaceForTheSlot(TransactionTestCase):
    def test_the_poster_mirrors_in_the_pass_the_nag_is_still_sending(self) -> None:
        self.enterContext(_quiet_hours_over())
        two_hours_after_the_first_post = dt.datetime.fromtimestamp(FIRST_POST_EPOCH, tz=dt.UTC) + dt.timedelta(hours=2)
        self.enterContext(
            patch("teatree.core.notify_question_drains.timezone.now", return_value=two_hours_after_the_first_post)
        )
        DeferredQuestion.record(
            "Should I archive the gadget board?",
            card=CARD,
            composed=True,
            slack_channel=CHANNEL,
            slack_ts=f"{FIRST_POST_EPOCH - 1}.0",
        )
        waiting = DeferredQuestion.record("Should I merge the widget change?", card=CARD, composed=True)
        nag_is_sending = threading.Event()
        nag = QuestionBacklogNagScanner(backend=_backend_holding_its_send(entered=nag_is_sending), user_id=OWNER)

        def scan_then_close_the_thread_connection() -> None:
            try:
                nag.scan()
            finally:
                connection.close()

        nag_thread = threading.Thread(target=scan_then_close_the_thread_connection)
        nag_thread.start()
        assert nag_is_sending.wait(timeout=5)

        signals = DeferredQuestionPosterScanner(backend=_backend(), user_id=OWNER).scan()
        nag_thread.join()

        waiting.refresh_from_db()
        assert [signal.payload for signal in signals] == [{"mirrored": 1, "total": 1}]
        assert waiting.slack_ts
