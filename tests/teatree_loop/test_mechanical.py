"""Mechanical action handlers — inline ticket transitions during a tick."""

import datetime as dt
from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import Session, Task, Ticket
from teatree.loop import mechanical
from teatree.loop.dispatch import ActionPayload, DispatchAction
from teatree.loop.mechanical import (
    HANDLERS,
    complete_ticket,
    ignore_disposed_ticket,
    reopen_ticket,
    reviewer_task_orphaned,
    reviewer_task_self_authored,
)
from teatree.loop.tick import TickReport
from teatree.loop.tick_recovery import _execute_mechanical
from tests.factories import record_test_plan


def _payload(**kwargs: object) -> ActionPayload:
    return cast("ActionPayload", kwargs)


def _run_mechanical(zone: str, **payload: object) -> TickReport:
    """Drive one mechanical action through ``_execute_mechanical``.

    This is the exact path that turns a handler exception into the
    every-tick WARN noise (``report.errors`` + an ERROR log on
    ``teatree.loop.tick_recovery``).
    """
    report = TickReport(started_at=dt.datetime.now(dt.UTC))
    report.actions = [
        DispatchAction(kind="mechanical", zone=zone, detail="x", payload=_payload(**payload)),
    ]
    _execute_mechanical(report)
    return report


class TestIgnoreDisposedTicket(TestCase):
    def test_transitions_ticket_to_ignored(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/1")
        ignore_disposed_ticket(_payload(ticket_id=ticket.pk, reason="duplicate"))
        ticket.refresh_from_db()
        assert ticket.state == "ignored"

    def test_no_op_when_ticket_id_missing(self) -> None:
        ignore_disposed_ticket(_payload(reason="duplicate"))  # should not raise

    def test_idempotent_on_already_ignored_ticket(self) -> None:
        """Re-dispositioning an already-ignored ticket is a clean no-op.

        Pre-fix this drove ``ticket.ignore()`` from state ``ignored`` —
        ``ignored`` is not a source state of the ``ignore`` transition, so
        django-fsm raised ``TransitionNotAllowed`` which ``_execute_mechanical``
        caught, recorded in ``report.errors`` and logged on every tick. The
        desired end state already holds, so this must be a silent no-op: no
        exception, no recorded error, no log line.
        """
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/1", state="ignored")

        with self.assertNoLogs("teatree.loop.tick_recovery", level="ERROR"):
            report = _run_mechanical("ticket_disposition", ticket_id=ticket.pk, reason="duplicate")

        assert report.errors == {}
        ticket.refresh_from_db()
        assert ticket.state == "ignored"


class TestCompleteTicket(TestCase):
    def test_advances_from_shipped_to_in_review(self) -> None:
        # Direct state injection bypasses the full FSM setup chain.
        Ticket.objects.filter().delete()
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/1", state="pr_opened")
        complete_ticket(_payload(ticket_id=ticket.pk))
        ticket.refresh_from_db()
        # The three sequential `if` blocks cascade through review_request → mark_merged
        # → retrospect on the same call.
        assert ticket.state in {"review_requested", "merged", "delivered", "retro_recorded"}

    def test_no_op_when_ticket_not_in_completable_state(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/2", state="scoped")
        complete_ticket(_payload(ticket_id=ticket.pk))
        ticket.refresh_from_db()
        assert ticket.state == "scoped"

    def test_no_op_when_ticket_id_missing(self) -> None:
        complete_ticket(_payload())


class TestCompleteTicketMidChainRefusal(TestCase):
    """The loop completion path must survive a mid-chain FSM/gate refusal.

    Pre-fix, ``complete_ticket`` cascaded ``request_review`` → ``mark_merged`` →
    ``retrospect`` with no ``atomic()`` per step and no refusal handling. A
    ``pr_opened`` ticket whose issue is done but which lacks merged-SHA evidence
    committed the ``request_review`` advance, then the merge-evidence gate on
    ``mark_merged`` raised ``NoMergeEvidenceError``. That escape landed in
    ``report.errors`` + an ERROR log on EVERY tick, on top of the already-persisted
    ``review_requested`` partial state. Routed through ``Ticket.advance_to_delivered`` the
    refusal is now caught: the partial progress persists (as the CLI sweep does),
    but no exception escapes the tick.
    """

    def test_mid_chain_gate_refusal_does_not_escape_the_tick(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/9", state="pr_opened")

        with self.assertNoLogs("teatree.loop.tick_recovery", level="ERROR"):
            report = _run_mechanical("ticket_completion", ticket_id=ticket.pk)

        assert report.errors == {}
        ticket.refresh_from_db()
        # request_review committed its own atomic step (partial progress);
        # mark_merged was gate-refused and rolled back — the walk stopped clean.
        assert ticket.state == Ticket.State.REVIEW_REQUESTED


class TestReopenTicket(TestCase):
    def test_transitions_shipped_ticket_back_to_started(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/1", state="pr_opened")
        reopen_ticket(_payload(ticket_id=ticket.pk, ticket_state="pr_opened"))
        ticket.refresh_from_db()
        assert ticket.state == "work_started"

    def test_a_shipped_ticket_with_a_current_plan_resumes_at_plan_recorded(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/2", state="pr_opened")
        record_test_plan(ticket)

        reopen_ticket(_payload(ticket_id=ticket.pk, ticket_state="pr_opened"))

        ticket.refresh_from_db()
        assert ticket.state == "plan_recorded"
        assert ticket.extra["reopened_from"] == "pr_opened"

    def test_no_op_when_ticket_id_missing(self) -> None:
        reopen_ticket(_payload(ticket_state="?"))

    def test_idempotent_when_already_started(self) -> None:
        """A re-emitted reopen signal on an already-WORK_STARTED ticket no-ops.

        ``reopen`` targets ``work_started`` but ``work_started`` is not one of its
        source states, so re-driving it on an already-reopened ticket raised
        the same ``TransitionNotAllowed`` every-tick noise as the ignore path.
        """
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/3", state="work_started")

        with self.assertNoLogs("teatree.loop.tick_recovery", level="ERROR"):
            report = _run_mechanical("ticket_reopen", ticket_id=ticket.pk, ticket_state="work_started")

        assert report.errors == {}
        ticket.refresh_from_db()
        assert ticket.state == "work_started"


class TestReviewerTaskOrphaned(TestCase):
    """Complete the orphaned reviewing task when MR is merged externally."""

    def _make_reviewer_ticket_with_pending_task(self, url: str) -> tuple[Ticket, Task]:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            issue_url=url,
            overlay="acme",
            extra={"reviewed_sha": "abc"},
        )
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            execution_reason="Review needed",
        )
        return ticket, task

    def test_completes_pending_reviewing_task(self) -> None:
        ticket, task = self._make_reviewer_ticket_with_pending_task("https://x/-/merge_requests/373")

        reviewer_task_orphaned(_payload(ticket_id=ticket.pk, url=ticket.issue_url))

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_no_op_when_ticket_id_missing(self) -> None:
        reviewer_task_orphaned(_payload(url="https://x/-/merge_requests/1"))  # must not raise

    def test_no_op_when_ticket_does_not_exist(self) -> None:
        reviewer_task_orphaned(_payload(ticket_id=99999, url="https://x/-/merge_requests/1"))

    def test_idempotent_on_already_completed_task(self) -> None:
        ticket, task = self._make_reviewer_ticket_with_pending_task("https://x/-/merge_requests/374")
        task.status = Task.Status.COMPLETED
        task.save(update_fields=["status"])

        # No open task to complete — handler is a no-op.
        reviewer_task_orphaned(_payload(ticket_id=ticket.pk, url=ticket.issue_url))

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_leaves_a_claimed_task_to_its_run(self) -> None:
        ticket, task = self._make_reviewer_ticket_with_pending_task("https://x/-/merge_requests/375")
        task.claim(claimed_by="worker-a")

        reviewer_task_orphaned(_payload(ticket_id=ticket.pk, url=ticket.issue_url, reason="PR merged"))

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.attempts.count() == 0

    def test_a_task_claimed_between_the_read_and_the_write_is_left_to_its_run(self) -> None:
        ticket, task = self._make_reviewer_ticket_with_pending_task("https://x/-/merge_requests/376")
        read = mechanical._pending_reviewing_tasks

        def read_then_lose_the_race(target: object) -> list[Task]:
            stale = list(read(target))
            Task.objects.get(pk=task.pk).claim(claimed_by="worker-b")
            return stale

        with patch("teatree.loop.mechanical._pending_reviewing_tasks", side_effect=read_then_lose_the_race):
            reviewer_task_orphaned(_payload(ticket_id=ticket.pk, url=ticket.issue_url, reason="PR merged"))

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "worker-b"
        assert task.attempts.count() == 0


class TestAutoCompletedReviewIsDistinguishableInTheLedger(TestCase):
    """#4308: a reviewing task that completed without reviewing must say so.

    Six of the last sixty completed reviewing tasks carried ZERO ``TaskAttempt`` rows, so
    "a review ran and found nothing" and "no review ever ran" were the same row. Three of
    them sat on one PR whose stale HOLD kept binding while it looked reviewed three times.
    """

    def _reviewer_ticket_with_pending_task(self, url: str) -> tuple[Ticket, Task]:
        ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url=url, overlay="acme")
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        return ticket, task

    def test_the_no_review_owed_skip_records_an_attempt_naming_why_no_verdict_exists(self) -> None:
        ticket, task = self._reviewer_ticket_with_pending_task("https://x/-/merge_requests/4308")

        reviewer_task_orphaned(_payload(ticket_id=ticket.pk, url=ticket.issue_url, reason="PR merged"))

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = task.attempts.get()
        assert attempt.exit_code == 0
        assert "no verdict" in attempt.result["summary"]
        assert "no review is owed (PR merged)" in attempt.result["summary"]
        assert "reviewing" not in Session.objects.get(pk=task.session_id).visited_phases

    def test_the_self_authored_skip_records_an_attempt_naming_why_no_verdict_exists(self) -> None:
        url = "https://github.com/souliane/teatree/pull/4309"
        ticket, task = self._reviewer_ticket_with_pending_task(url)

        reviewer_task_self_authored(_payload(ticket_id=ticket.pk, url=url))

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = task.attempts.get()
        assert "no verdict" in attempt.result["summary"]
        assert "self-authored" in attempt.result["summary"]


class TestReviewerTaskSelfAuthoredAuthorTrust(TestCase):
    """An untrusted public-repo author never gets the 'no self-review' skip."""

    def _make_reviewer_ticket_with_pending_task(self, url: str) -> tuple[Ticket, Task]:
        ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url=url, overlay="acme")
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            execution_reason="Review needed",
        )
        return ticket, task

    def test_an_author_on_no_list_closes_the_task_on_a_public_repository_too(self) -> None:
        url = "https://github.com/souliane/teatree/pull/4242"
        ticket, task = self._make_reviewer_ticket_with_pending_task(url)
        with patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False):
            reviewer_task_self_authored(_payload(ticket_id=ticket.pk, url=url, author="someone-in-no-list"))
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_no_author_payload_keeps_legacy_self_authored_close(self) -> None:
        url = "https://github.com/souliane/teatree/pull/4243"
        ticket, task = self._make_reviewer_ticket_with_pending_task(url)
        reviewer_task_self_authored(_payload(ticket_id=ticket.pk, url=url))
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED


class TestHandlersRegistry:
    def test_registry_maps_kind_to_handler(self) -> None:
        assert HANDLERS["ticket_disposition"] is ignore_disposed_ticket
        assert HANDLERS["ticket_completion"] is complete_ticket
        assert HANDLERS["ticket_reopen"] is reopen_ticket
        assert HANDLERS["reviewer_task_orphaned"] is reviewer_task_orphaned
