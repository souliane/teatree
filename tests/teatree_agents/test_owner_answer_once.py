import logging
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError

from teatree.agents.reactive_envelope_recorders import record_reactive_envelopes
from teatree.core.models import DeferredQuestion, PendingChatInjection, Session, Task, Ticket
from tests._row_lock import lock_timeout_of, row_locked_by_another_session

CHANNEL = "D0OWNER"
SLACK_TS = "1791889000.000100"
RETRY_LOGGER = "teatree.core.modelkit.db_retry"
INJECTION_TABLE = "teatree_pending_chat_injection"
LOCK_TIMEOUT_MILLISECONDS = 200


def _owner_dm_task() -> Task:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        short_description="Reply to the owner's direct message",
        state=Ticket.State.WORK_STARTED,
        overlay="acme",
        extra={"slack_answer": {"channel": CHANNEL, "slack_ts": SLACK_TS, "question": "hi"}},
    )
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="answering"))
    task.claim(claimed_by="loop-slot")
    return task


def _backend(response: object = None) -> MagicMock:
    backend = MagicMock()
    backend.post_reply.return_value = {"ok": True, "ts": "1791934000.000100"} if response is None else response
    return backend


def _backend_that_raises() -> MagicMock:
    backend = MagicMock()
    backend.post_reply.side_effect = RuntimeError("slack down")
    return backend


def _answer(task: Task, backend: MagicMock | None) -> None:
    with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
        record_reactive_envelopes(
            task, {"summary": "drafted", "answer": {"text": "Got it, working."}}, phase="answering"
        )


def _question() -> PendingChatInjection:
    return PendingChatInjection.objects.create(overlay="acme", channel=CHANNEL, slack_ts=SLACK_TS, text="hi")


def _answered_by_the_agent(row: PendingChatInjection) -> None:
    PendingChatInjection.agent_answered_question(row.slack_ts)


def _answered_in_thread(row: PendingChatInjection) -> None:
    PendingChatInjection.retire_answered_in_thread(row.slack_ts)


@pytest.mark.django_db
class TestAnOwnerAnswerIsPostedOnce:
    @pytest.mark.parametrize("answer", [_answered_by_the_agent, _answered_in_thread])
    def test_a_rerun_after_the_question_was_answered_posts_nothing(
        self, answer: Callable[[PendingChatInjection], None]
    ) -> None:
        answer(_question())
        backend = _backend()

        _answer(_owner_dm_task(), backend)

        backend.post_reply.assert_not_called()
        assert DeferredQuestion.objects.count() == 0

    @pytest.mark.parametrize(("answer", "cards"), [(_answered_by_the_agent, 0), (None, 1)])
    def test_with_no_messaging_backend_an_answered_question_opens_no_approval_card(
        self, answer: Callable[[PendingChatInjection], None] | None, cards: int
    ) -> None:
        row = _question()
        if answer:
            answer(row)

        _answer(_owner_dm_task(), None)

        assert DeferredQuestion.objects.count() == cards

    def test_an_unanswered_question_is_posted_once_and_stamped(self) -> None:
        row = _question()
        backend = _backend()

        _answer(_owner_dm_task(), backend)

        backend.post_reply.assert_called_once_with(channel=CHANNEL, ts=SLACK_TS, text="Got it, working.")
        row.refresh_from_db()
        assert row.answered_at is not None

    def test_another_question_already_answered_does_not_suppress_this_answer(self) -> None:
        earlier = PendingChatInjection.objects.create(
            overlay="acme", channel=CHANNEL, slack_ts="1791800000.000100", text="earlier"
        )
        _answered_by_the_agent(earlier)
        row = _question()
        backend = _backend()

        _answer(_owner_dm_task(), backend)

        backend.post_reply.assert_called_once()
        row.refresh_from_db()
        assert row.answered_at is not None

    def test_a_question_with_no_row_is_still_posted(self) -> None:
        backend = _backend()

        _answer(_owner_dm_task(), backend)

        backend.post_reply.assert_called_once()
        assert DeferredQuestion.objects.count() == 0

    @pytest.mark.parametrize("backend", [_backend({"ok": False, "error": "channel_not_found"}), _backend_that_raises()])
    def test_a_post_that_fails_falls_back_to_the_approval_card_and_stamps_nothing(self, backend: MagicMock) -> None:
        row = _question()
        task = _owner_dm_task()

        _answer(task, backend)

        assert DeferredQuestion.objects.get().parked_task_id == task.pk
        row.refresh_from_db()
        assert row.answered_at is None


class _RetryLog(logging.Handler):
    def __init__(self, release: Callable[[], None] | None) -> None:
        super().__init__(logging.INFO)
        self.release = release
        self.transient: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if "db_retry: transient" in record.getMessage():
            self.transient.append(record.getMessage())
            if self.release is not None:
                self.release()


@contextmanager
def _watching_the_retries(release: Callable[[], None] | None = None) -> Iterator[_RetryLog]:
    handler = _RetryLog(release)
    logger = logging.getLogger(RETRY_LOGGER)
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


@pytest.mark.django_db(transaction=True)
class TestTheStampSurvivesATransientRowLock:
    def test_a_lock_that_clears_within_the_retries_still_stamps_the_answer(self) -> None:
        row = _question()
        task = _owner_dm_task()
        backend = _backend()

        with lock_timeout_of(LOCK_TIMEOUT_MILLISECONDS), ExitStack() as row_lock:
            row_lock.enter_context(row_locked_by_another_session(INJECTION_TABLE, row.pk))
            with _watching_the_retries(row_lock.close) as retries:
                _answer(task, backend)

        backend.post_reply.assert_called_once()
        assert len(retries.transient) == 1
        row.refresh_from_db()
        assert row.answered_at is not None
        assert DeferredQuestion.objects.count() == 0

    def test_a_lock_that_outlasts_the_retries_is_raised_not_swallowed(self) -> None:
        row = _question()
        task = _owner_dm_task()

        with (
            row_locked_by_another_session(INJECTION_TABLE, row.pk),
            lock_timeout_of(LOCK_TIMEOUT_MILLISECONDS),
            _watching_the_retries() as retries,
            pytest.raises(OperationalError, match="lock timeout"),
        ):
            _answer(task, _backend())

        assert len(retries.transient) == 2
