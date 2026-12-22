"""A halt card that never reaches the owner is a health signal naming the lever; a card the sweep creates is posted."""

import datetime as dt
import json
import re
import tempfile
from contextlib import AbstractContextManager
from itertools import count
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.factory.operational_health import reconcile_health
from teatree.core.models import KnownIssue, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.question_heal import withhold
from teatree.loop.owner_card_composer import RESOLVER_ID, compose_row, settle
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from teatree.loop.tick import TickReport, TickRequest, run_tick
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets import asks, halts
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets import (
    _DEFECT,
    _fail_the_investigation,
    _failed,
    _pending,
    _reviewer,
    _started,
)
from tests.teatree_started_tickets.test_started_tickets_venue_limit import _blockers, _report_blocker

_OWNER = "U0OWNER"
_QUESTION = "Should the factory go ahead with the change you were shown?"
_WHY = "Only you can say whether this changes how the factory behaves."
_GRACE_MINUTES = 10


def _halt_card(ticket: Ticket, *, minutes_old: float = 0, kind: asks.AskKind = asks.AskKind.HALT) -> DeferredQuestion:
    card = asks.record_ask(ticket, kind, anchor_pk=1, problem="the review stopped", now=timezone.now())
    DeferredQuestion.objects.filter(pk=card.pk).update(created_at=timezone.now() - dt.timedelta(minutes=minutes_old))
    card.refresh_from_db()
    return card


def _undelivered() -> list[HealthSignal]:
    return [signal for signal in DefaultOverlay().get_health_signals() if signal.kind == "undelivered_halt_card"]


def _quiet_hours(*, on: bool) -> AbstractContextManager[MagicMock]:
    return patch("teatree.core.notify_question_drains.owner_quiet_at", return_value=on)


def _model_answer(_facts: str, **_kwargs: object) -> str:
    return json.dumps({"decide": "ask", "reason": "needs them", "question": _QUESTION, "why": _WHY})


def _model_drop(_facts: str, **_kwargs: object) -> str:
    return json.dumps({"decide": "drop", "reason": "nothing to decide"})


def _ready_to_be_asked(number: int, *, state: str = Ticket.State.CODED, phase: str = "testing") -> Ticket:
    """A halt whose investigation failed: the next sweep is the one that asks the owner."""
    ticket = _started(number, state=state)
    _failed(ticket, phase, hours_ago=0, error=_DEFECT)
    _failed(ticket, phase, hours_ago=0, error=_DEFECT)
    sweep()
    _fail_the_investigation(ticket)
    return ticket


def _halt_card_of(ticket: Ticket) -> DeferredQuestion:
    return DeferredQuestion.objects.get(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:{asks.AskKind.HALT}:")


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-OWNER"
    posted = count(1)
    backend.post_message.side_effect = lambda *_args, **_kwargs: {"ok": True, "ts": f"1700000000.{next(posted):06d}"}
    backend.get_permalink.return_value = "https://acme.slack.com/archives/D-OWNER/p1700000000000000"
    return backend


def _worker_tick(backend: MagicMock, directory: Path) -> TickReport:
    """One public loop tick: the recovery chain, which runs the sweep, then the poster."""
    poster = DeferredQuestionPosterScanner(backend=backend, user_id=_OWNER)
    with patch("teatree.loop.tick_recovery._recovery_prelude_due", return_value=True):
        return run_tick(TickRequest(scanners=[poster]), statusline_path=directory / "statusline", colorize=False)


class TestAnUndeliveredHaltCardIsAHealthSignal(TestCase):
    def setUp(self) -> None:
        self.ticket = _started(390, state=Ticket.State.TESTED)
        self.enterContext(_quiet_hours(on=False))

    def test_an_owner_card_still_unposted_after_the_grace_names_the_card_the_ticket_and_the_lever(self) -> None:
        card = _halt_card(self.ticket, minutes_old=_GRACE_MINUTES + 1)

        [signal] = _undelivered()

        assert signal.severity == "warning"
        assert str(card.pk) in signal.fingerprint
        assert f"#{card.pk}" in signal.summary
        assert self.ticket.issue_url in signal.summary
        assert "still pending" in signal.summary
        assert "stays stopped" in signal.summary
        assert f"tasks create {self.ticket.pk} --phase reviewing" in signal.summary
        assert [again.fingerprint for again in _undelivered()] == [signal.fingerprint]

    def test_a_card_inside_the_grace_is_not_a_signal(self) -> None:
        _halt_card(self.ticket, minutes_old=_GRACE_MINUTES - 1)

        assert _undelivered() == []

    def test_an_old_unposted_card_is_not_a_signal_in_the_owners_quiet_hours(self) -> None:
        _halt_card(self.ticket, minutes_old=_GRACE_MINUTES + 1)

        with _quiet_hours(on=True):
            assert _undelivered() == []

    def test_a_withheld_card_is_a_signal_at_once(self) -> None:
        withhold(_halt_card(self.ticket), ["the question is too long"])

        [signal] = _undelivered()

        assert "withheld" in signal.summary

    def test_a_card_the_composer_dismissed_is_a_signal_at_once(self) -> None:
        _halt_card(self.ticket).mark_stale("no owner answer is needed", resolver_id=RESOLVER_ID)

        [signal] = _undelivered()

        assert "dropped by the card composer" in signal.summary

    def test_a_card_the_ladder_dismissed_is_not_a_signal(self) -> None:
        _halt_card(self.ticket).mark_stale("superseded", resolver_id=asks.SUPERSEDED_BY)

        assert _undelivered() == []

    def test_a_delivered_card_is_not_a_signal(self) -> None:
        card = _halt_card(self.ticket, minutes_old=60)
        card.mark_mirrored(channel="D-OWNER", slack_ts="1700000000.000100")

        assert _undelivered() == []

    def test_an_answered_card_is_not_a_signal(self) -> None:
        card = _halt_card(self.ticket, minutes_old=60)
        DeferredQuestion.objects.filter(pk=card.pk).update(answered_at=timezone.now(), answer_text="rework")

        assert _undelivered() == []

    def test_only_the_halt_card_of_a_live_author_ticket_is_a_signal(self) -> None:
        reviewer = _reviewer(391)
        _failed(reviewer, "reviewing")
        left_by_an_older_run = DeferredQuestion.objects.create(
            question=_QUESTION,
            dedupe_marker=asks.ask_marker(reviewer, asks.AskKind.HALT, 1),
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        )
        withhold(left_by_an_older_run, ["the question is too long"])
        _halt_card(self.ticket, minutes_old=60, kind=asks.AskKind.CANCEL)
        _halt_card(_started(395, state=Ticket.State.MERGED), minutes_old=60)

        assert _undelivered() == []


class TestADroppedHaltCardIsReportedAndItsLeverRestartsTheTicket(TestCase):
    def test_running_the_lever_for_a_dropped_card_queues_the_phase_the_ticket_stopped_at_and_clears_the_signal(
        self,
    ) -> None:
        for number, state, phase in ((392, Ticket.State.CODED, "testing"), (394, Ticket.State.TESTED, "reviewing")):
            with self.subTest(phase):
                ticket = _ready_to_be_asked(number, state=state, phase=phase)
                with _quiet_hours(on=False), patch("teatree.loop.owner_card_composer._model_turn", _model_drop):
                    sweep()
                    DeferredQuestionPosterScanner(backend=_backend(), user_id=_OWNER).scan()
                card = _halt_card_of(ticket)
                assert (card.dismissed_at is not None, card.slack_ts) == (True, "")
                sweep()
                assert _pending(ticket) == []
                [signal] = _undelivered()
                lever = re.search(r"tasks create (\d+) --phase (\w+)", signal.summary)
                assert lever is not None

                call_command(
                    "tasks",
                    "create",
                    int(lever[1]),
                    phase=lever[2],
                    reason="the halt card was dropped before the owner saw it",
                )

                assert [task.phase for task in _pending(ticket)] == [phase]
                assert _undelivered() == []


class TestTheHaltCardAWorkerTickCreatesIsPostedByThatTick(TransactionTestCase):
    # the scan phase reads on pool threads, so the rows are committed; a flush drops the seeded loops and presets
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(_quiet_hours(on=False))
        self.enterContext(patch("teatree.loop.owner_card_composer._model_turn", _model_answer))
        # committed rows run the on-commit hooks: the repeat-failure triage would hold each ticket on its own task
        self.enterContext(patch("teatree.core.models.task_attempt.record_repeat_failure"))

    def test_a_card_created_behind_two_others_is_still_worded_and_posted_by_the_tick_that_creates_it(self) -> None:
        for number in (396, 397):
            _ready_to_be_asked(number)
        ticket = _ready_to_be_asked(393)

        report = _worker_tick(_backend(), self.directory)

        card = _halt_card_of(ticket)
        assert report.errors == {}
        assert card.slack_ts
        assert card.composed_at is not None

    def test_a_slack_outage_leaves_the_card_pending_and_reported_and_a_later_tick_posts_it_once(self) -> None:
        ticket = _ready_to_be_asked(399)
        delivered: list[str] = []
        backend = _backend()
        posting = backend.post_message.side_effect

        def outage(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"ok": False, "error": "service_unavailable"}

        def recorded(*args: object, **kwargs: object) -> dict[str, object]:
            posted = posting(*args, **kwargs)
            delivered.append(str(posted["ts"]))
            return posted

        backend.post_message.side_effect = outage
        _worker_tick(backend, self.directory)
        card = _halt_card_of(ticket)
        assert (card.slack_ts, card.dismissed_at, card.composed_at is None) == ("", None, False)
        after_the_grace = timezone.now() + dt.timedelta(minutes=_GRACE_MINUTES + 1)
        with patch("django.utils.timezone.now", return_value=after_the_grace):
            [signal] = _undelivered()
        assert "still pending" in signal.summary

        backend.post_message.side_effect = recorded
        _worker_tick(backend, self.directory)
        _worker_tick(backend, self.directory)

        card.refresh_from_db()
        assert card.slack_ts
        assert len(delivered) == 1
        assert _undelivered() == []


class TestAFailedWordingNeverBreaksTheSweep(TestCase):
    def test_the_halt_card_is_still_created_and_left_to_the_poster(self) -> None:
        ticket = _ready_to_be_asked(398)

        with (
            patch("teatree.started_tickets.halts.word_halt_now", side_effect=RuntimeError("model unavailable")),
            self.assertLogs("teatree.started_tickets.sweep", level="ERROR"),
        ):
            sweep()

        assert _halt_card_of(ticket).composed_at is None


class TestAHaltCardHeldForTheFactoryToCheckIsNotWordedAgain(TestCase):
    def test_wording_the_halt_card_now_takes_no_model_turn_for_a_held_card(self) -> None:
        ticket = _started(392, state=Ticket.State.TESTED)
        card = _halt_card(ticket)
        held = json.dumps({"decide": "ask", "reason": "x", "question": _QUESTION, "why": _WHY, "manual_step": "a key"})
        assert settle(card, compose_row(card, one_shot=lambda _facts: held)) == "held"
        turn = MagicMock(side_effect=_model_answer)

        with patch("teatree.loop.owner_card_composer._model_turn", turn):
            halts.word_halt_now(ticket)

        turn.assert_not_called()
        card.refresh_from_db()
        assert card.composed_at is None


class TestTheHealthReconcileRecordsTheBlocker(TestCase):
    def test_a_reported_blocker_becomes_an_open_known_issue(self) -> None:
        ticket = _started(394, state=Ticket.State.TESTED)
        _report_blocker(ticket)
        [signal] = _blockers()

        reconcile_health()

        issue = KnownIssue.objects.get(fingerprint=signal.fingerprint)
        assert issue.resolved_at is None
        assert issue.kind == "review_blocker"
        assert ticket.issue_url in issue.summary
