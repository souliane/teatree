"""Behaviour tests for :class:`DeferredQuestionPosterScanner`.

The tick-level peer of :class:`UndeliveredNotifyScanner`: it drains
un-mirrored ``DeferredQuestion`` rows through
:func:`teatree.core.notify_question_drains.drain_unmirrored_deferred_questions` so a
headless ``needs_user_input`` STOP (and the orphaned stall-escalation
rows) reach the user's Slack DM. Side-effecting; emits a signal only when
it actually mirrors something.
"""

from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase

from teatree.core.models import DeferredQuestion, Ticket
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.owner_card_composer import held_cards
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from teatree.loop.scanners.scan_deadline import scanner_deadline


class TestDeferredQuestionPosterScanner(TestCase):
    def test_no_signal_when_nothing_mirrored(self) -> None:
        with patch(
            "teatree.core.notify_question_drains.drain_unmirrored_deferred_questions",
            return_value=(0, 0),
        ):
            assert DeferredQuestionPosterScanner().scan() == []

    def test_emits_signal_when_questions_mirrored(self) -> None:
        deadline = 123.0
        with (
            patch(
                "teatree.core.notify_question_drains.drain_unmirrored_deferred_questions",
                return_value=(1, 2),
            ) as drain,
            scanner_deadline(deadline),
        ):
            signals = DeferredQuestionPosterScanner().scan()
        assert drain.call_args.kwargs["deadline"] is deadline
        assert len(signals) == 1
        assert signals[0].kind == "deferred_question.mirrored"
        assert signals[0].payload == {"mirrored": 1, "total": 2}

    def test_db_unavailable_is_silent_noop(self) -> None:
        with patch(
            "teatree.core.notify_question_drains.drain_unmirrored_deferred_questions",
            side_effect=OperationalError("no such table: teatree_deferred_question"),
        ):
            assert DeferredQuestionPosterScanner().scan() == []

    def test_a_failed_drain_reaches_the_tick_error_surface(self) -> None:
        with patch(
            "teatree.core.notify_question_drains.drain_unmirrored_deferred_questions", side_effect=RuntimeError("boom")
        ):
            _, signals, error = _run_job(_ScannerJob(scanner=DeferredQuestionPosterScanner(), overlay=""))
        assert (signals, error) == ([], "RuntimeError: boom")


class TestAWithdrawnCardIsNeverWorded(TestCase):
    def test_a_pending_per_ticket_hold_card_is_withdrawn_before_the_composer_spends_a_turn_on_it(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.IGNORED)
        card = DeferredQuestion.objects.create(
            question="Should I open the merge request for this reviewed ticket that is still held?",
            dedupe_marker=f"held-review:{ticket.pk}:2026-11-19T00:00:00+00:00",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        )
        worded: list[list[int]] = []

        def compose(**_: object) -> None:
            worded.append([row.pk for row in held_cards()])

        with (
            patch("teatree.loop.owner_card_composer.compose_pending", side_effect=compose),
            patch("teatree.core.notify_question_drains.drain_unmirrored_deferred_questions", return_value=(0, 0)),
        ):
            DeferredQuestionPosterScanner().scan()

        card.refresh_from_db()
        assert card.status == DeferredQuestion.STATUS_DISMISSED
        assert worded == [[]]
