"""Intake keeps moving while started work gets its action or a bounded wait."""

import datetime as dt
import itertools
import math
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import IntakeScanCursor, Session, Task, TaskAttempt, Ticket, UnclaimedIntakeCandidate
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.types import validated_ticket_extra
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.tick_recovery import _reap_stale_task_claims
from teatree.loop.transient_requeue import escalation_marker, requeue_transient_failed
from teatree.started_tickets.intake import IntakeAssessment, assess
from teatree.started_tickets.intake_notice import IntakeNoticeScanner
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Context, Kind, classify
from tests._intake_kit import (
    BILLINGAPI_ISSUE,
    ISSUE,
    OVERLAY,
    busy,
    claimed,
    colleague_issue,
    factory_scanner,
    scan,
    scanner,
    started,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]


class TestIntakeProgress:
    def test_a_free_slot_admits_a_ticket_and_the_idle_ticket_gets_its_phase_in_one_tick(self):
        idle = started(730, state=Ticket.State.PLAN_RECORDED)
        before = assess(OVERLAY, 2)

        _reap_stale_task_claims()
        signals = scan(factory_scanner(colleague_issue(731), limit=2))
        errors = {}
        persist_agent_actions(dispatch(signals), errors=errors)

        assert before.moves_on_first == (idle.issue_url,)
        assert before.unexplained == 1
        assert (before.holders, before.unmoved) == ((), 1)
        assert errors == {}
        admitted = Ticket.objects.get(issue_url=BILLINGAPI_ISSUE.format(731))
        assert admitted.overlay == OVERLAY
        assert list(admitted.tasks.values_list("phase", "status")) == [("planning", Task.Status.PENDING)]
        assert list(idle.tasks.values_list("phase", "status")) == [("coding", Task.Status.PENDING)]
        sweep()
        assert idle.tasks.count() == 1

    def test_an_idle_ticket_in_another_overlay_cannot_hold_this_boxs_intake(self):
        started(730, overlay="another-overlay")
        assessment = assess(OVERLAY, 1)
        assert not assessment.holds
        assert assessment.holders == ()
        assert assessment.unexplained == 1

    def test_ticket_wait_records_a_reason_and_expires_back_into_the_existing_sweep(self, monkeypatch):
        ticket = claimed(started(730)).ticket
        now = timezone.now()
        until = now + dt.timedelta(hours=4)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "fixture-session")
        with patch("django.utils.timezone.now", return_value=now):
            call_command(
                "ticket",
                "wait",
                str(ticket.pk),
                "--reason",
                "Waiting for fixture dependency",
                "--until",
                until.isoformat(),
                stdout=StringIO(),
            )
            ticket.refresh_from_db()
            wait = ticket.extra["recorded_wait"]
            assert wait == {
                "reason": "Waiting for fixture dependency",
                "until": until.isoformat(),
                "set_at": now.isoformat(),
                "set_by": "fixture-session",
            }
            assert validated_ticket_extra(ticket.extra)["recorded_wait"] == wait
            reading = classify(ticket, Context.build())
            assert reading.kind == Kind.WAITING
            assert wait["reason"] in reading.reason
            assert until.isoformat() in reading.reason
            assert assess(OVERLAY, 1).holders == ()
            assert sweep()[0].action == "none: waiting"
            assert ticket.tasks.count() == 0

        the_factorys = patch("teatree.started_tickets.ended_wait.start_on_standing_yes", return_value=True)
        with patch("django.utils.timezone.now", return_value=until), the_factorys:
            ticket.refresh_from_db()
            assert classify(ticket, Context.build()).kind == Kind.IDLE
            assert sweep()[0].action.startswith("scheduled planning task")
            assert ticket.tasks.count() == 1

    @pytest.mark.parametrize(
        ("reason", "expiry"), [(" ", "future"), ("dependency", "bad"), ("dependency", "naive"), ("dependency", "past")]
    )
    def test_ticket_wait_refuses_an_unbounded_or_expired_wait(self, reason, expiry):
        ticket = started(730)
        now = timezone.now()
        times = {
            "future": (now + dt.timedelta(hours=1)).isoformat(),
            "bad": "not-a-time",
            "naive": "2030-01-01T00:00:00",
            "past": now.isoformat(),
        }
        with patch("django.utils.timezone.now", return_value=now), pytest.raises(SystemExit):
            call_command(
                "ticket",
                "wait",
                str(ticket.pk),
                "--reason",
                reason,
                "--until",
                times[expiry],
                stdout=StringIO(),
                stderr=StringIO(),
            )
        ticket.refresh_from_db()
        assert "recorded_wait" not in ticket.extra

    @pytest.mark.parametrize(("count", "budget"), [(10, 3), (6, 3), (1, 3), (8, 1)])
    @pytest.mark.parametrize("nits", [False, True])
    def test_budgeted_passes_finish_the_queue_without_losing_earlier_waiting_rows(self, count, budget, nits):
        issues = [colleague_issue(number) for number in range(1, count + 1)]
        if nits:
            for issue in issues[::2]:
                issue["labels"].append("nit")
        intake = scanner(*issues, limit=100)
        intake.can_claim = False
        intake.pass_budget_seconds = budget + 1
        stale = UnclaimedIntakeCandidate.objects.create(overlay=OVERLAY, issue_url=BILLINGAPI_ISSUE.format(999))
        examined = set()
        now = timezone.now()

        for index in range(math.ceil(count / budget)):
            ticks = itertools.count(0.0)
            intake.monotonic = ticks.__next__
            moment = now + dt.timedelta(minutes=index)
            with patch("django.utils.timezone.now", return_value=moment):
                assert scan(intake) == []
            this_pass = set(
                UnclaimedIntakeCandidate.objects.filter(overlay=OVERLAY, last_seen_at=moment).values_list(
                    "issue_url", flat=True
                )
            )
            assert not examined & this_pass
            examined |= this_pass

        assert examined == {issue["web_url"] for issue in issues}
        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.consecutive_incomplete_passes == 0
        assert cursor.last_complete_at == moment
        assert IntakeScanCursor.objects.resume_after(OVERLAY) == ""
        assert (
            set(UnclaimedIntakeCandidate.objects.filter(overlay=OVERLAY).values_list("issue_url", flat=True))
            == examined
        )
        assert not UnclaimedIntakeCandidate.objects.filter(pk=stale.pk).exists()

        ticks = itertools.count(0.0)
        intake.monotonic = ticks.__next__
        intake.pass_budget_seconds = 2
        scan(intake)
        assert IntakeScanCursor.objects.get(overlay=OVERLAY).last_issue_url == issues[0]["web_url"]

    @pytest.mark.parametrize("tail_disappears", [False, True])
    def test_a_deferred_candidate_takes_the_next_free_slot_after_a_partial_pass(self, tail_disappears):
        issues = [colleague_issue(number) for number in (1, 2)]
        intake = scanner(*issues, limit=1)
        intake.can_claim = False
        intake.pass_budget_seconds = 2
        intake.monotonic = itertools.count(0.0).__next__

        assert scan(intake) == []
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == {issues[0]["web_url"]}
        assert UnclaimedIntakeCandidate.objects.filter(issue_url=issues[0]["web_url"]).exists()

        intake = scanner(*(issues[:1] if tail_disappears else issues), limit=1)
        intake.pass_budget_seconds = 2
        intake.monotonic = itertools.count(0.0).__next__

        signals = scan(intake)

        assert [signal.payload["url"] for signal in signals] == [issues[0]["web_url"]]
        assert not UnclaimedIntakeCandidate.objects.filter(issue_url=issues[0]["web_url"]).exists()
        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        # The retry of the deferred candidate does not spend the discovery budget, so the second candidate is examined
        # in the same pass and the cycle completes.
        assert cursor.consecutive_incomplete_passes == 0

    def test_a_held_issue_note_carries_the_actual_reason_and_its_holders(self):
        ticket = busy(730)
        candidate = UnclaimedIntakeCandidate.objects.create(overlay=OVERLAY, issue_url=BILLINGAPI_ISSUE.format(731))
        intake = scanner(limit=1)
        notices = IntakeNoticeScanner(host=intake.host, overlay_name=OVERLAY, limit=1)
        assessment = assess(OVERLAY, 1)

        text = notices._note(candidate, assessment, timezone.now())

        assert assessment.reason in text
        assert ticket.issue_url in text
        assert "1 started ticket(s) or claims hold the 1 intake slot(s)" in text

    def test_a_specific_hold_note_does_not_erase_the_named_reason(self):
        candidate = UnclaimedIntakeCandidate.objects.create(overlay=OVERLAY, issue_url=BILLINGAPI_ISSUE.format(731))
        notices = IntakeNoticeScanner(host=scanner(limit=1).host, overlay_name=OVERLAY, limit=1)
        reason = f"waiting for an action on {ISSUE.format(730)}"
        assessment = IntakeAssessment(reason=reason, moves_on_first=(ISSUE.format(730),))
        assert reason in notices._note(candidate, assessment, timezone.now())

    @pytest.mark.parametrize("empty", [False, True])
    def test_a_disappeared_tail_completes_the_pass_instead_of_pinning_the_cursor(self, empty):
        issues = [colleague_issue(number) for number in (1, 2)]
        IntakeScanCursor.objects.record_pass(OVERLAY, last_issue_url=issues[0]["web_url"], complete=False)
        intake = scanner(*([] if empty else issues[:1]), limit=100)
        intake.can_claim = False

        assert scan(intake) == []

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.consecutive_incomplete_passes == 0
        assert cursor.last_complete_at is not None
        assert IntakeScanCursor.objects.resume_after(OVERLAY) == ""
        assert scan(intake) == []
        assert UnclaimedIntakeCandidate.objects.count() == (0 if empty else 1)

    def test_a_partial_pass_removes_a_waiting_row_once_its_ticket_exists(self):
        issues = [colleague_issue(number) for number in (1, 2)]
        UnclaimedIntakeCandidate.objects.create(overlay=OVERLAY, issue_url=issues[0]["web_url"])
        Ticket.objects.create(overlay=OVERLAY, issue_url=issues[0]["web_url"])
        intake = scanner(*issues, limit=100)
        intake.can_claim = False
        intake.pass_budget_seconds = 2
        intake.monotonic = itertools.count(0.0).__next__

        assert scan(intake) == []

        assert IntakeScanCursor.objects.get(overlay=OVERLAY).consecutive_incomplete_passes == 1
        assert not UnclaimedIntakeCandidate.objects.filter(issue_url=issues[0]["web_url"]).exists()

    def test_a_candidate_that_cannot_be_decided_keeps_its_waiting_witness(self, caplog):
        issue = colleague_issue(1)
        UnclaimedIntakeCandidate.objects.create(overlay=OVERLAY, issue_url=issue["web_url"])
        intake = scanner(issue, limit=100)
        claim_error = RuntimeError("fixture forge unavailable")

        assert scan(intake, claim_error=claim_error) == []

        assert any(record.exc_info and record.exc_info[1] is claim_error for record in caplog.records)
        assert UnclaimedIntakeCandidate.objects.filter(issue_url=issue["web_url"]).exists()

    def test_a_recorded_wait_defers_an_older_answer_until_it_expires(self):
        ticket = started(730)
        question = DeferredQuestion.record("Resume this fixture?", dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}")
        question.apply_answer("resume", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        now = timezone.now()
        until = now + dt.timedelta(hours=1)
        call_command(
            "ticket",
            "wait",
            str(ticket.pk),
            "--reason",
            "fixture dependency",
            "--until",
            until.isoformat(),
            stdout=StringIO(),
        )

        outcomes = sweep()

        question.refresh_from_db()
        assert question.applied_at is None
        assert ticket.tasks.count() == 0
        assert [outcome.kind for outcome in outcomes] == ["waiting"]
        with patch("django.utils.timezone.now", return_value=until):
            sweep()
        question.refresh_from_db()
        assert question.applied_at is not None
        assert list(ticket.tasks.values_list("phase", flat=True)) == ["planning"]

    def test_a_recorded_wait_defers_shipping_settlement(self):
        ticket = started(730, state=Ticket.State.SELF_REVIEWED)
        ticket.merge_extra(
            set_keys={
                "shipping_hold": {
                    "reason": "fixture hold",
                    "skipped": "",
                    "held_at": timezone.now().isoformat(),
                    "checked_at": "",
                }
            }
        )
        until = timezone.now() + dt.timedelta(hours=1)
        call_command(
            "ticket",
            "wait",
            str(ticket.pk),
            "--reason",
            "fixture dependency",
            "--until",
            until.isoformat(),
            stdout=StringIO(),
        )
        ticket.refresh_from_db()
        before = ticket.extra.copy()

        outcomes = sweep()

        ticket.refresh_from_db()
        assert ticket.extra == before
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert [outcome.kind for outcome in outcomes] == ["waiting"]
        assert ticket.tasks.count() == 0

    def test_a_recorded_wait_covers_transient_retry_in_the_real_recovery_tick(self):
        ticket = started(730, state=Ticket.State.PLAN_RECORDED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error="outage_death: connection refused"
        )
        until = timezone.now() + dt.timedelta(hours=1)
        call_command(
            "ticket",
            "wait",
            str(ticket.pk),
            "--reason",
            "fixture dependency",
            "--until",
            until.isoformat(),
            stdout=StringIO(),
        )

        _reap_stale_task_claims()

        task.refresh_from_db()
        ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert classify(ticket, Context.build()).kind == Kind.WAITING
        with patch("django.utils.timezone.now", return_value=until):
            _reap_stale_task_claims()
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_a_recorded_wait_covers_both_settlers_in_the_real_recovery_tick(self):
        ticket = started(None, state=Ticket.State.SELF_REVIEWED)
        ticket.merge_extra(
            set_keys={
                "shipping_hold": {
                    "reason": "fixture hold",
                    "skipped": "",
                    "held_at": timezone.now().isoformat(),
                    "checked_at": "",
                }
            }
        )
        until = timezone.now() + dt.timedelta(hours=1)
        call_command(
            "ticket",
            "wait",
            str(ticket.pk),
            "--reason",
            "fixture dependency",
            "--until",
            until.isoformat(),
            stdout=StringIO(),
        )
        ticket.refresh_from_db()
        before = ticket.extra.copy()

        _reap_stale_task_claims()

        ticket.refresh_from_db()
        assert ticket.extra == before
        assert ticket.tasks.count() == 0
        with patch("django.utils.timezone.now", return_value=until):
            _reap_stale_task_claims()
        ticket.refresh_from_db()
        assert ticket.extra != before

    @pytest.mark.parametrize("answer", ["ignore", "resume"])
    def test_a_shared_answer_reaches_the_waiting_subject_after_expiry(self, answer):
        tickets = [started(number) for number in (730, 731)]
        tasks = []
        for ticket in tickets:
            session = Session.objects.create(ticket=ticket, agent_id="planning")
            task = Task.objects.create(
                ticket=ticket, session=session, phase="planning", status=Task.Status.FAILED, execution_reason=HALT_STAMP
            )
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="fixture failure")
            tasks.append(task)
        question = DeferredQuestion.record(
            "How should these fixtures proceed?", dedupe_marker=escalation_marker(tasks[0])
        )
        question.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        until = timezone.now() + dt.timedelta(hours=1)
        call_command(
            "ticket",
            "wait",
            str(tickets[0].pk),
            "--reason",
            "fixture dependency",
            "--until",
            until.isoformat(),
            stdout=StringIO(),
        )

        sweep()
        sweep()

        question.refresh_from_db()
        assert question.applied_at is None
        assert tickets[0].tasks.count() == 1
        if answer == "resume":
            assert tickets[1].tasks.count() == 2
        else:
            tickets[1].refresh_from_db()
            assert tickets[1].state == Ticket.State.IGNORED
        with patch("django.utils.timezone.now", return_value=until):
            sweep()
            sweep()
        question.refresh_from_db()
        assert question.applied_at is not None
        if answer == "resume":
            assert [ticket.tasks.count() for ticket in tickets] == [2, 2]
        else:
            for ticket in tickets:
                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.IGNORED

    def test_a_wait_recorded_after_retry_selection_prevents_the_reopen(self):
        ticket = started(730, state=Ticket.State.PLAN_RECORDED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error="outage_death: connection refused"
        )
        until = timezone.now() + dt.timedelta(hours=1)
        recorded = False
        selected = False

        def record_after_selection(execute, sql, params, many, context):
            nonlocal recorded, selected
            result = execute(sql, params, many, context)
            if sql.lstrip().startswith("SELECT") and 'FROM "teatree_task"' in sql and '"teatree_ticket"."extra"' in sql:
                selected = True
            if selected and not recorded and sql.startswith("SAVEPOINT"):
                recorded = True
                call_command(
                    "ticket",
                    "wait",
                    str(ticket.pk),
                    "--reason",
                    "fixture dependency",
                    "--until",
                    until.isoformat(),
                    stdout=StringIO(),
                )
            return result

        with connection.execute_wrapper(record_after_selection):
            requeue_transient_failed()

        assert recorded
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    @pytest.mark.parametrize("claim_fails", [False, True])
    def test_deferred_retries_never_take_the_discovery_budget(self, claim_fails):
        issues = [colleague_issue(number) for number in range(1, 4)]
        first = issues[0]["web_url"]
        budget = 1

        for index in range(math.ceil(len(issues) / budget)):
            intake = scanner(*issues, limit=100)
            intake.can_claim = index > 0
            intake.pass_budget_seconds = budget + 1
            intake.monotonic = itertools.count(0.0).__next__
            original = type(intake)._append_claim

            def append(self, issue, url, verdict, signals, _original=original):
                if claim_fails and url == first:
                    msg = "example claim failure"
                    raise RuntimeError(msg)
                return _original(self, issue, url, verdict, signals)

            with patch.object(type(intake), "_append_claim", append):
                scan(intake)

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.consecutive_incomplete_passes == 0
        assert cursor.last_complete_at is not None
