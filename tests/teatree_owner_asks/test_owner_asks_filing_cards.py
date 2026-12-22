"""A message the owner sent before owner messages were filed becomes a request only on their yes to one card."""

import datetime as dt
import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from teatree.agents import one_shot
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import Task
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.owner_card_composer import compose_pending
from teatree.loop.question_binding import resolve_answer
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_confirmation import DROP_LABEL
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import AskState
from teatree.owner_asks.dispatch import tick
from teatree.owner_asks.filing import filing_started_at
from teatree.owner_asks.filing_cards import FILE_LABEL, FILING_MARKER_PREFIX, card_awaiting_settlement
from tests._card_options import check_offered_choices
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase, PostedCardThread, asks, filed_ask, owner_dm, switch_loop
from tests._owner_channel import answer_on_slack
from tests._owner_grant_kit import widest_grant

TYPED = "write every review summary in the author voice and never paste what the requester typed in chat"
SUMMARY = "Review summaries are written in the author's voice and never repeat what the requester typed."
SENT_AT = "1795700002.000300"


def _message(ts: str = SENT_AT, *, before_filing_started: bool = True) -> OwnerAskMessage:
    owner_dm(ts, text=TYPED)
    message = OwnerAskMessage.objects.get(durable_key__endswith=ts)
    if before_filing_started:
        started = filing_started_at()
        assert started is not None
        OwnerAskMessage.objects.filter(pk=message.pk).update(captured_at=started - dt.timedelta(days=3))
        message.refresh_from_db()
    return message


def _file_as_request(message: OwnerAskMessage, *extra: str) -> tuple[int, str]:
    return asks("file", str(message.pk), "--summary", SUMMARY, *extra)


def _cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=FILING_MARKER_PREFIX).order_by("pk"))


def _owner_answers(card: DeferredQuestion, answer: str) -> None:
    assert card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None


def _composer_decides(decide: str) -> str:
    return json.dumps({"decide": decide, "reason": "the summary already says it is covered"})


class TestARequestForAnOldMessageAsksTheOwnerFirst(OwnerWithTheLoopOnTestCase):
    def test_it_files_nothing_and_raises_one_card_that_shows_the_summary_and_asks_for_a_yes(self) -> None:
        message = _message()

        code, out = _file_as_request(message)

        [card] = _cards()
        shown = QuestionCard.from_row(card.evidence, card.options_json)
        message.refresh_from_db()
        assert code == 0
        assert f"question {card.pk}" in out
        assert (message.disposition, message.summary) == (Disposition.UNFILED, SUMMARY)
        assert not OwnerAsk.objects.exists()
        assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert shown is not None
        assert shown.quoted == SUMMARY
        assert shown.options[0].label == FILE_LABEL

    def test_a_second_request_for_the_same_message_is_refused_while_the_first_card_waits(self) -> None:
        message = _message()
        _file_as_request(message)

        with pytest.raises(CommandError, match="waits on question"):
            _file_as_request(message)

        assert len(_cards()) == 1

    def test_no_second_filer_starts_while_the_card_waits(self) -> None:
        message = _message()
        assert tick(timezone.now()).filing == [message.pk]
        Task.objects.update(status=Task.Status.FAILED, created_at=timezone.now() - dt.timedelta(hours=2))
        _file_as_request(message)

        report = tick(timezone.now())

        assert report.filing == []
        assert Task.objects.count() == 1

    def test_a_request_with_no_summary_raises_no_card(self) -> None:
        message = _message()

        with pytest.raises(CommandError, match="no summary"):
            asks("file", str(message.pk))

        assert not _cards()

    def test_a_stale_card_lets_the_next_filer_ask_again_under_its_own_marker(self) -> None:
        message = _message()
        _file_as_request(message)
        [first] = _cards()
        first.mark_stale("nobody answered", resolver_id="age ceiling")

        _file_as_request(message)

        assert len({card.dedupe_marker for card in _cards()}) == 2


class TestTheOwnersAnswerSettlesTheMessage(OwnerWithTheLoopOnTestCase):
    def test_each_emitted_filing_choice_settles_the_message_once(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()

        def check(label: str) -> None:
            _owner_answers(card, label)
            tick(timezone.now())
            tick(timezone.now())
            message.refresh_from_db()
            card.refresh_from_db()
            assert card.applied_at is not None
            if label == FILE_LABEL:
                [ask] = OwnerAsk.objects.all()
                assert (message.disposition, message.ask_id) == (Disposition.FILED, ask.pk)
                assert ask.state == AskState.ASKED
            elif label == DROP_LABEL:
                assert message.disposition == Disposition.NOT_AN_ASK
                assert str(card.pk) in message.disposition_reason
                assert not OwnerAsk.objects.exists()
            else:
                pytest.fail(f"No filing outcome for {label}")

        check_offered_choices(card, check)

    def test_a_typed_answer_that_only_begins_with_yes_records_it_as_no_ask_naming_the_card(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        _owner_answers(card, "yesterday's ask 3 already covers it")

        tick(timezone.now())

        message.refresh_from_db()
        assert (message.disposition, str(card.pk) in message.disposition_reason) == (Disposition.NOT_AN_ASK, True)
        assert not OwnerAsk.objects.exists()

    def test_a_typed_bare_yes_files_it_as_a_new_request(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        _owner_answers(card, "Yes.")

        tick(timezone.now())

        message.refresh_from_db()
        assert message.disposition == Disposition.FILED

    def test_a_qualified_stored_yes_does_not_confirm_filing(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        _owner_answers(card, f"{FILE_LABEL}\nYes, but only for the existing request.")

        tick(timezone.now())

        message.refresh_from_db()
        assert message.disposition == Disposition.NOT_AN_ASK
        assert not OwnerAsk.objects.exists()

    def test_a_yes_settled_under_a_recorded_grant_settles_nothing_and_the_owner_is_asked_again(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        widest_grant()
        call_command("questions", "answer", str(card.pk), FILE_LABEL, stderr=StringIO())
        card.refresh_from_db()

        tick(timezone.now())

        message.refresh_from_db()
        assert card.resolved_via == DeferredQuestion.ResolvedVia.AGENT
        assert (message.disposition, card_awaiting_settlement(message.pk)) == (Disposition.UNFILED, None)
        assert not OwnerAsk.objects.exists()

        assert _file_as_request(message)[0] == 0
        second = _cards()[-1]
        _owner_answers(second, FILE_LABEL)
        tick(timezone.now())
        message.refresh_from_db()
        assert message.disposition == Disposition.FILED

    def test_dismissing_the_card_is_a_no(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        DeferredQuestion.objects.filter(pk=card.pk).update(
            dismissed_at=timezone.now(), resolved_via=DeferredQuestion.ResolvedVia.OPERATOR
        )

        tick(timezone.now())

        message.refresh_from_db()
        assert message.disposition == Disposition.NOT_AN_ASK
        assert not OwnerAsk.objects.exists()

    def test_a_card_nobody_answered_leaves_the_message_unfiled(self) -> None:
        message = _message()
        _file_as_request(message)

        report = tick(timezone.now())

        message.refresh_from_db()
        assert (report.decided, message.disposition) == ([], Disposition.UNFILED)

    def test_the_answer_is_applied_while_the_ask_loop_is_off(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        _owner_answers(card, FILE_LABEL)
        switch_loop(on=False)

        report = tick(timezone.now())

        message.refresh_from_db()
        assert (report.enabled, message.disposition) == (False, Disposition.FILED)


class TestTheOwnersSlackAnswerIsAppliedWhenHeGivesIt(OwnerWithTheLoopOnTestCase):
    def test_a_yes_on_slack_files_it_with_no_tick_and_says_so_in_the_card_thread(self) -> None:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        thread = PostedCardThread(self, card)

        with self.captureOnCommitCallbacks(execute=True):
            answer_on_slack(card, FILE_LABEL)

        message.refresh_from_db()
        card.refresh_from_db()
        assert message.disposition == Disposition.FILED
        assert card.applied_at is not None
        assert "filed as a request" in thread.said()


class TestTheSlackReplyBindingKeepsTheBareYesRule(OwnerWithTheLoopOnTestCase):
    def _settle_reply(self, reply: str) -> OwnerAskMessage:
        message = _message()
        _file_as_request(message)
        [card] = _cards()
        reading = InboundReading(
            intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
        )

        with patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 1}'):
            answer = resolve_answer(reply, card, reader=lambda _text: reading, in_words=True)

        assert answer is not None
        _owner_answers(card, answer)
        tick(timezone.now())
        message.refresh_from_db()
        return message

    def test_a_conditional_reply_does_not_file_even_when_the_reader_selects_yes(self) -> None:
        message = self._settle_reply("Yes, but only for the existing request.")

        assert message.disposition == Disposition.NOT_AN_ASK
        assert not OwnerAsk.objects.exists()

    def test_a_short_reply_does_not_become_a_bare_yes(self) -> None:
        message = self._settle_reply("Not yet, wait.")

        assert message.disposition == Disposition.NOT_AN_ASK
        assert not OwnerAsk.objects.exists()

    def test_a_bare_yes_bound_from_slack_files_it(self) -> None:
        message = self._settle_reply("Yes.")

        assert message.disposition == Disposition.FILED

    def test_the_explicit_numbered_affirmative_option_files_it(self) -> None:
        message = self._settle_reply("1")

        assert message.disposition == Disposition.FILED


class TestOnlyTheOwnerAnswersTheCard(OwnerWithTheLoopOnTestCase):
    def _compose_then_tick(self, decide: str) -> tuple[OwnerAskMessage, DeferredQuestion, int]:
        message = _message()
        _file_as_request(message)
        [card] = _cards()

        report = compose_pending(one_shot=lambda _facts: _composer_decides(decide))

        ticked = tick(timezone.now())
        message.refresh_from_db()
        assert (ticked.decided, ticked.filing) == ([], [])
        return message, card, report.failed

    def test_the_card_composer_cannot_act_on_it(self) -> None:
        message, card, failed = self._compose_then_tick("act")

        assert (failed, message.disposition) == (1, Disposition.UNFILED)
        assert card_awaiting_settlement(message.pk) == card

    def test_the_card_composer_cannot_drop_it(self) -> None:
        message, card, failed = self._compose_then_tick("drop")

        assert (failed, message.disposition) == (1, Disposition.UNFILED)
        assert card_awaiting_settlement(message.pk) == card
        assert Task.objects.count() == 0


class TestWhatNeedsNoCard(OwnerWithTheLoopOnTestCase):
    def test_an_old_message_the_filer_found_covered_is_closed_with_its_reason_and_no_question(self) -> None:
        message = _message()

        code, _ = asks("file", str(message.pk), "--not-an-ask", "ask 3 already covers it")

        message.refresh_from_db()
        assert code == 0
        assert (message.disposition, message.disposition_reason) == (Disposition.NOT_AN_ASK, "ask 3 already covers it")
        assert not _cards()

    def test_an_old_message_filed_onto_an_open_ask_is_filed_without_a_question(self) -> None:
        message = _message()
        ask = filed_ask()

        _file_as_request(message, "--ask", str(ask.pk))

        message.refresh_from_db()
        assert (message.disposition, message.ask_id) == (Disposition.FILED, ask.pk)
        assert not _cards()

    def test_a_message_sent_after_filing_started_is_filed_without_a_question(self) -> None:
        message = _message(before_filing_started=False)

        _file_as_request(message)

        message.refresh_from_db()
        assert message.disposition == Disposition.FILED
        assert not _cards()
