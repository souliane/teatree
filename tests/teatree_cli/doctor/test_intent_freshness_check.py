"""``_check_intent_freshness`` — the `t3 doctor` "no owner-intent silently rots" gate.

The directive loop once sat masked for ~8 days while owner directives piled up at
``CAPTURED``, never interpreted, producing ZERO signal. This gate HARD-FAILs when a
consumable intent queue is non-empty while its consumer is not live, and WARNs when a
live consumer lets an item age past the freshness threshold. The pure
:func:`intent_freshness_findings` is exercised against an injected clock; the wrapper
runs against the real Loop table + directive/question queues.
"""

import io
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest import mock
from unittest.mock import MagicMock

from django.test import TestCase

from teatree.cli.doctor.checks_intent import (
    INTENT_FRESHNESS_THRESHOLD,
    IntentItem,
    IntentQueue,
    _check_intent_freshness,
    _gather_intent_queues,
    intent_freshness_findings,
)
from teatree.core.asking.standing_question import capture_and_ask
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.factory.factory_signals import FactorySignalsReport, SignalVerdict
from teatree.core.models import DeferredQuestion, Directive, Loop
from teatree.loop.scanners import DeferredQuestionPosterScanner
from teatree.loop.self_improve.budget import BudgetVerdict
from teatree.loops.registry import iter_loops
from teatree.loops.shared.guards import GuardSeams
from tests._owner_channel import OWNER_DECISION, answer_on_slack

_NOW = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)


def _item(ref: str, *, age_hours: float) -> IntentItem:
    return IntentItem(ref=ref, created_at=_NOW - timedelta(hours=age_hours))


def _queue(*, live: bool, pending: tuple[IntentItem, ...]) -> IntentQueue:
    return IntentQueue(
        label="directive",
        consumer_loop="directive_loop",
        remediation="unmask it: t3 loop resume directive_loop --emergency",
        consumer_live=live,
        pending=pending,
    )


class TestIntentFreshnessFindings:
    """The pure red→green contract, driven by an injected clock."""

    def test_dead_consumer_with_pending_work_is_a_gating_fail_naming_items(self) -> None:
        queue = _queue(live=False, pending=(_item("directive #12", age_hours=200),))
        findings = intent_freshness_findings([queue], now=_NOW)
        assert len(findings) == 1
        assert findings[0].gating is True
        assert "FAIL" in findings[0].message
        assert "directive #12" in findings[0].message
        assert "t3 loop resume directive_loop --emergency" in findings[0].message

    def test_dead_consumer_finding_subsumes_staleness_one_finding_only(self) -> None:
        # A dead consumer with BOTH a stale and a fresh item still emits exactly one
        # gating finding — the dead-consumer bug short-circuits per-item staleness.
        queue = _queue(live=False, pending=(_item("directive #1", age_hours=200), _item("directive #2", age_hours=1)))
        findings = intent_freshness_findings([queue], now=_NOW)
        assert len(findings) == 1
        assert findings[0].gating is True
        assert "2 directive item(s)" in findings[0].message

    def test_live_consumer_with_stale_item_is_a_nongating_warn(self) -> None:
        queue = _queue(live=True, pending=(_item("directive #7", age_hours=30),))
        findings = intent_freshness_findings([queue], now=_NOW)
        assert len(findings) == 1
        assert findings[0].gating is False
        assert "WARN" in findings[0].message
        assert "directive #7" in findings[0].message
        assert "aging" in findings[0].message

    def test_live_consumer_with_fresh_item_yields_nothing(self) -> None:
        queue = _queue(live=True, pending=(_item("directive #7", age_hours=1),))
        assert intent_freshness_findings([queue], now=_NOW) == []

    def test_empty_queue_yields_nothing_even_when_consumer_is_dead(self) -> None:
        assert intent_freshness_findings([_queue(live=False, pending=())], now=_NOW) == []

    def test_threshold_boundary_is_inclusive(self) -> None:
        exact = _queue(live=True, pending=(_item("directive #9", age_hours=24),))
        assert len(intent_freshness_findings([exact], now=_NOW, threshold=INTENT_FRESHNESS_THRESHOLD)) == 1

    def test_message_is_stable_as_the_queue_ages(self) -> None:
        # The watchdog content-hashes the message into its idempotency key, so an age
        # that ticks hourly would re-DM the owner every hour the queue sits.
        queue = _queue(live=False, pending=(_item("directive #1", age_hours=200),))
        first = intent_freshness_findings([queue], now=_NOW)[0].message
        later = intent_freshness_findings([queue], now=_NOW + timedelta(hours=10))[0].message
        assert first == later

    def test_enumeration_is_bounded_with_an_and_n_more_tail(self) -> None:
        items = tuple(_item(f"directive #{n}", age_hours=200) for n in range(20))
        message = intent_freshness_findings([_queue(live=False, pending=items)], now=_NOW)[0].message
        assert "and 15 more" in message
        assert "directive #19" not in message


def _open_directive_consumer() -> GuardSeams:
    """Seams that make the directive guard chain allow, as its tick would."""
    report = FactorySignalsReport(
        window_days=28, generated_at=datetime(2026, 1, 1, tzinfo=UTC), signals=[], verdict=SignalVerdict.OK
    )
    return GuardSeams(signal_report=report, budget=BudgetVerdict.allow())


def _run(
    *,
    open_directive_consumer: bool = False,
) -> tuple[bool, str]:
    # The budget seam is always pinned: unpinned it samples the RUNNING box's RAM, so a
    # machine past the 85% ceiling refuses the guard chain and reds this suite for a
    # reason no part of it is about.
    seams = _open_directive_consumer() if open_directive_consumer else GuardSeams(budget=BudgetVerdict.allow())
    buf = io.StringIO()
    with redirect_stdout(buf):
        ok = _check_intent_freshness(seams=seams)
    return ok, buf.getvalue()


def _backdate_directive(directive: Directive, *, hours: float) -> None:
    from django.utils import timezone

    Directive.objects.filter(pk=directive.pk).update(created_at=timezone.now() - timedelta(hours=hours))


class TestCheckIntentFreshness(TestCase):
    """The ORM-reading wrapper against the real Loop table (seeded default loops)."""

    def test_empty_queues_pass_silently(self) -> None:
        ok, out = _run()
        assert ok is True
        assert out == ""

    def test_stuck_directive_with_masked_loop_fails_and_names_it(self) -> None:
        # The mask is STATED, never inherited: the shipped `present` preset now admits every
        # loop, so a test relying on the default would be asserting the opposite case.
        Loop.objects.filter(name="directive_loop").update(enabled=False)
        directive = Directive.objects.capture("cap 1 PR per repo", source=Directive.Source.CLI)
        _backdate_directive(directive, hours=200)
        ok, out = _run()
        assert ok is False
        assert "FAIL" in out
        assert f"directive #{directive.pk}" in out
        assert "directive_loop" in out

    def test_an_unmasked_loop_is_a_live_consumer(self) -> None:
        # With the loop unmasked, the queue has a consumer and a fresh directive is silent.
        Loop.objects.filter(name="directive_loop").update(enabled=True)
        Directive.objects.capture("cap 1 PR per repo", source=Directive.Source.CLI)
        ok, out = _run()
        assert ok is True
        assert "FAIL" not in out

    def test_stuck_directive_with_live_consumer_warns_but_does_not_gate(self) -> None:
        Loop.objects.filter(name="directive_loop").update(enabled=True)
        directive = Directive.objects.capture("cap 1 PR per repo", source=Directive.Source.CLI)
        _backdate_directive(directive, hours=30)
        ok, out = _run(open_directive_consumer=True)
        assert ok is True
        assert "WARN" in out
        assert f"directive #{directive.pk}" in out

    def test_fresh_directive_with_live_consumer_is_silent(self) -> None:
        Loop.objects.filter(name="directive_loop").update(enabled=True)
        Directive.objects.capture("cap 1 PR per repo", source=Directive.Source.CLI)
        ok, out = _run(open_directive_consumer=True)
        assert ok is True
        assert out == ""

    def test_unmirrored_owner_question_with_masked_inbox_loop_fails(self) -> None:
        Loop.objects.filter(name="inbox").update(enabled=False)
        Loop.objects.filter(name="dispatch").update(enabled=True)
        question = DeferredQuestion.record("Which target branch — main or develop?", session_id="s1", **OWNER_DECISION)
        assert question.slack_ts == ""
        ok, out = _run()
        assert ok is False
        assert "FAIL" in out
        assert f"question #{question.pk}" in out
        assert "'inbox' consumer is not live" in out
        assert "t3 loop resume inbox --emergency" in out

    def test_unmirrored_owner_question_with_live_inbox_and_masked_dispatch_is_silent(self) -> None:
        Loop.objects.filter(name="inbox").update(enabled=True)
        Loop.objects.filter(name="dispatch").update(enabled=False)
        DeferredQuestion.record("Which target branch — main or develop?", session_id="s1", **OWNER_DECISION)
        ok, out = _run()
        assert ok is True
        assert out == ""

    def test_the_owner_question_consumer_is_the_loop_whose_jobs_hold_the_card_poster(self) -> None:
        posting_loops = [
            loop.name
            for loop in iter_loops()
            if DeferredQuestionPosterScanner
            in {type(job.scanner) for job in loop.build_jobs(messaging=MagicMock(spec=MessagingBackend))}
        ]
        owner_queue = next(queue for queue in _gather_intent_queues({}) if queue.label == "owner-question")
        assert posting_loops == [owner_queue.consumer_loop]

    def test_delivered_owner_question_with_masked_inbox_loop_does_not_gate(self) -> None:
        # A MIRRORED question has been fully drained by the inbox loop's poster —
        # it stays `pending` only until the HUMAN answers, so a masked inbox loop
        # must not red the box on it.
        Loop.objects.filter(name="inbox").update(enabled=False)
        question = DeferredQuestion.record("Which target branch — main or develop?", session_id="s1", **OWNER_DECISION)
        question.mark_mirrored(channel="C1", slack_ts="1700000000.1")
        ok, out = _run()
        assert ok is True
        assert out == ""

    def test_clarifying_directive_awaiting_the_human_does_not_gate(self) -> None:
        # A CLARIFYING directive whose clarify questions are UNANSWERED is the OWNER's
        # work, not the directive loop's — `_advance_clarifying` returns `waiting`
        # (`awaiting_clarification`). Structurally identical to a DELIVERED-but-unanswered
        # question, so a masked directive_loop must not red the box on it.
        directive = Directive.objects.capture("ambiguous", source=Directive.Source.CLI)
        directive.mark_clarifying()
        clarify = DeferredQuestion.record("which?", options_hash=f"directive_clarify:{directive.pk}:0:0")
        clarify.mark_mirrored(channel="C1", slack_ts="1700000000.1")
        _backdate_directive(directive, hours=200)
        ok, out = _run()
        assert ok is True
        assert out == ""

    def test_answered_clarifying_directive_is_still_consumer_work(self) -> None:
        # Every clarify question answered but not yet re-interpreted IS the directive
        # loop's work (`_advance_clarifying` re-dispatches), so a masked loop gates.
        Loop.objects.filter(name="directive_loop").update(enabled=False)
        directive = Directive.objects.capture("ambiguous", source=Directive.Source.CLI)
        directive.mark_clarifying()
        clarify = DeferredQuestion.record("which?", options_hash=f"directive_clarify:{directive.pk}:0:0")
        DeferredQuestion.consume(clarify.pk, answer="this one")
        ok, out = _run()
        assert ok is False
        assert "FAIL" in out
        assert f"directive #{directive.pk}" in out

    def test_a_directive_whose_question_waits_on_the_owner_does_not_gate(self) -> None:
        Loop.objects.filter(name="directive_loop").update(enabled=False)
        directive = capture_and_ask("cap 1 PR per repo", source=Directive.Source.CLI)
        directive.ratify_question.mark_mirrored(channel="C1", slack_ts="1700000000.1")
        _backdate_directive(directive, hours=200)
        assert _run() == (True, "")

        answer_on_slack(directive.ratify_question, "Always, for new work")
        ok, out = _run()
        assert ok is False
        assert f"directive #{directive.pk}" in out

    def test_a_check_that_cannot_read_is_a_failure(self) -> None:
        with mock.patch("teatree.loops.enable_verdict.effective_verdicts", side_effect=RuntimeError("no such table")):
            ok, out = _run()
        assert ok is False
        assert "FAIL" in out
        assert "could not be checked" in out

    def test_internal_audience_question_is_ignored(self) -> None:
        # Only ADMIN_QUESTION rows are owner intent; INTERNAL (self-health) rows never
        # reach the owner and must not gate the check.
        Loop.objects.filter(name="inbox").update(enabled=False)
        DeferredQuestion.record("repair stalled", session_id="s1")
        ok, out = _run()
        assert ok is True
        assert out == ""


class TestDirectiveConsumerNeedsADriver(TestCase):
    """A consumer with no driver is not live, however clear its mask and guards read.

    The case: ``directive_loop`` is ``off_live_tick``, so the live
    fan-out never built it a job and the timer reconciler never built it a chain — and
    the promised cron was never installed. An unmasked row with clear intake
    guards must then gate, not degrade to a WARN.
    """

    _SEAM = "teatree.loops.loop_staleness.driverless_loops"

    def test_a_driverless_loop_gates_even_with_the_mask_and_guards_clear(self) -> None:
        Loop.objects.filter(name="directive_loop").update(enabled=True)
        directive = Directive.objects.capture("cap 1 PR per repo", source=Directive.Source.CLI)
        _backdate_directive(directive, hours=200)
        with mock.patch(self._SEAM, return_value=("directive_loop",)):
            ok, out = _run(open_directive_consumer=True)
        assert ok is False
        assert "FAIL" in out
        assert f"directive #{directive.pk}" in out
        assert "driver" in out

    def test_a_driven_loop_with_clear_guards_stays_a_non_gating_warn(self) -> None:
        Loop.objects.filter(name="directive_loop").update(enabled=True)
        directive = Directive.objects.capture("cap 1 PR per repo", source=Directive.Source.CLI)
        _backdate_directive(directive, hours=30)
        with mock.patch(self._SEAM, return_value=()):
            ok, out = _run(open_directive_consumer=True)
        assert ok is True
        assert "WARN" in out
        assert "FAIL" not in out
