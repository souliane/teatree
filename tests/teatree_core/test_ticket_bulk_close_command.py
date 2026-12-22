"""``t3 <overlay> ticket bulk-close`` — the no-bulk-close chokepoint CLI.

A batch over ``BULK_CLOSE_THRESHOLD`` (5) tickets is refused unless every
id is echoed in ``--confirm``; a batch at or under the threshold closes without
confirmation. Closing = the ``ignore`` FSM transition.
"""

import io
import json
import re
from typing import cast

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.bulk_close_gate import BULK_CLOSE_THRESHOLD
from teatree.core.gates.fix_dod_gate import FixRecordDodError
from teatree.core.modelkit.phases import BACKLOG_SWEEP_PHASE
from teatree.core.models import Task, Ticket
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from tests._declared_repos import declaring, entry
from tests._expedite_kit import admin_expedite
from tests.factories import SessionFactory, TaskFactory, waive_rubric
from tests.teatree_core.conftest import record_confirmed_merge_for_test


def _tickets(n: int) -> list[Ticket]:
    return [Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED) for _ in range(n)]


class TicketBulkCloseTest(TestCase):
    def test_batch_at_threshold_closes_without_confirmation(self) -> None:
        tickets = _tickets(BULK_CLOSE_THRESHOLD)
        ids = ",".join(str(t.pk) for t in tickets)
        result = cast("dict[str, object]", call_command("ticket", "bulk-close", "--ids", ids))
        assert result["closed"] is True
        for t in tickets:
            t.refresh_from_db()
            assert t.state == Ticket.State.IGNORED

    def test_batch_above_threshold_refused_without_tokens(self) -> None:
        tickets = _tickets(BULK_CLOSE_THRESHOLD + 1)
        ids = ",".join(str(t.pk) for t in tickets)
        result = cast("dict[str, object]", call_command("ticket", "bulk-close", "--ids", ids))
        assert result["refused"] is True
        # Nothing was closed.
        for t in tickets:
            t.refresh_from_db()
            assert t.state == Ticket.State.WORK_STARTED

    def test_batch_above_threshold_closes_with_all_tokens(self) -> None:
        tickets = _tickets(BULK_CLOSE_THRESHOLD + 1)
        ids = ",".join(str(t.pk) for t in tickets)
        result = cast(
            "dict[str, object]",
            call_command("ticket", "bulk-close", "--ids", ids, "--confirm", ids),
        )
        assert result["closed"] is True
        assert len(result["closed_ids"]) == BULK_CLOSE_THRESHOLD + 1
        for t in tickets:
            t.refresh_from_db()
            assert t.state == Ticket.State.IGNORED

    def test_missing_ids_exits_nonzero(self) -> None:
        with pytest.raises(SystemExit):
            call_command("ticket", "bulk-close")

    def test_uncloseable_ticket_refused_cleanly_and_rolls_back(self) -> None:
        # A ticket already in a terminal state (IGNORED) cannot transition to
        # IGNORED again — the FSM raises TransitionNotAllowed. bulk-close must
        # surface that as a clean refusal (not a traceback), and the atomic
        # block must roll back so no sibling ticket in the batch is closed.
        closeable = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        already_closed = Ticket.objects.create(overlay="test", state=Ticket.State.IGNORED)
        ids = f"{closeable.pk},{already_closed.pk}"
        result = cast("dict[str, object]", call_command("ticket", "bulk-close", "--ids", ids))
        assert result["refused"] is True
        assert "cannot be closed" in cast("str", result["reason"])
        closeable.refresh_from_db()
        assert closeable.state == Ticket.State.WORK_STARTED  # rolled back, not closed


class TicketBulkCloseLoopSweepScopeTest(TestCase):
    def _bulk_close_as_a_backlog_sweep(self, tickets: list[Ticket], *, own_run: bool = True) -> dict[str, object]:
        ids = ",".join(str(t.pk) for t in tickets)
        with (
            declaring(
                [
                    entry("factory", "org/factory", actions=["read", "write_issue", "comment", "sweep_issues"]),
                    entry("product", "org/repo"),
                ],
                factory_repo="factory",
            ),
            scoped_environ({RUN_TASK_ENV: str(TaskFactory(phase=BACKLOG_SWEEP_PHASE).pk)}),
        ):
            begun = io.StringIO()
            call_command("ticket", "sweep-begin", "--json", stdout=begun)
            run_id = json.loads(begun.getvalue())["run_id"] if own_run else ""
            return cast("dict[str, object]", call_command("ticket", "bulk-close", "--ids", ids, sweep_run_id=run_id))

    def test_a_backlog_sweep_task_closes_no_row_outside_the_factorys_own_repositories(self) -> None:
        factory = Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/org/factory/-/issues/1")
        product = Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/org/repo/-/issues/2")
        issueless = Ticket.objects.create(overlay="test")

        result = self._bulk_close_as_a_backlog_sweep([factory, product, issueless])

        reason = cast("str", result["reason"])
        assert result["refused"] is True
        assert re.search(rf"\b{product.pk} \(refusing {re.escape(product.issue_url)}:", reason)
        assert re.search(rf"\b{issueless.pk} \(refusing :", reason)
        assert "org/factory" not in reason
        states = Ticket.objects.filter(pk__in=[factory.pk, product.pk, issueless.pk]).values_list("state", flat=True)
        assert set(states) == {Ticket.State.NOT_STARTED}

    def test_a_backlog_sweep_task_closes_the_factory_repositorys_rows_under_its_own_run_only(self) -> None:
        factory = Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/org/factory/-/issues/1")

        refused = self._bulk_close_as_a_backlog_sweep([factory], own_run=False)
        assert "under the open run its task began" in cast("str", refused["reason"])
        assert self._bulk_close_as_a_backlog_sweep([factory])["closed"] is True
        factory.refresh_from_db()
        assert factory.state == Ticket.State.IGNORED


class TicketIntegrationReviewOverrideTest(TestCase):
    def test_records_override_reason(self) -> None:
        ticket = Ticket.objects.create(overlay="test", repos=["org/a", "org/b"])
        result = cast(
            "dict[str, object]",
            call_command("ticket", "integration-review-override", str(ticket.pk), "--reason", "coordinated hotfix"),
        )
        ticket.refresh_from_db()
        assert ticket.extra["integration_review_override"]["reason"] == "coordinated hotfix"
        assert result["ticket_id"] == int(ticket.pk)

    def test_blank_reason_exits_nonzero(self) -> None:
        ticket = Ticket.objects.create(overlay="test", repos=["org/a", "org/b"])
        with pytest.raises(SystemExit):
            call_command("ticket", "integration-review-override", str(ticket.pk), "--reason", "  ")
        ticket.refresh_from_db()
        assert "integration_review_override" not in (ticket.extra or {})


class TicketFixRecordOverrideTest(TestCase):
    """``fix-record-override`` — the audited exception the FixRecord DoD gate's message names.

    The gate prescribes this command; without it the documented exception would be
    unreachable: a legitimately-exempt fix had no way through at
    all. ``fix_record`` supplies the ROUTE (the agent's ``fix_record`` envelope member); this is the
    exception beside it, so the refusal message finally names something that exists.
    """

    def test_records_override_reason(self) -> None:
        ticket = Ticket.objects.create(overlay="test", kind=Ticket.Kind.FIX)
        result = cast(
            "dict[str, object]",
            call_command("ticket", "fix-record-override", str(ticket.pk), "--reason", "one-char typo, no root cause"),
        )
        ticket.refresh_from_db()
        assert ticket.extra["fix_record_override"]["reason"] == "one-char typo, no root cause"
        assert result["ticket_id"] == int(ticket.pk)

    def test_the_override_unblocks_delivery(self) -> None:
        """The whole point: the gate passes on a fix-ticket carrying no FixRecord."""
        ticket = Ticket.objects.create(overlay="test", kind=Ticket.Kind.FIX, state=Ticket.State.RETRO_RECORDED)
        record_confirmed_merge_for_test(ticket)
        waive_rubric(ticket)
        with pytest.raises(FixRecordDodError):
            ticket.mark_delivered()
        call_command("ticket", "fix-record-override", str(ticket.pk), "--reason", "mis-classified: pure docs change")
        ticket.refresh_from_db()
        ticket.mark_delivered()
        assert ticket.state == Ticket.State.DELIVERED

    def test_blank_reason_exits_nonzero(self) -> None:
        ticket = Ticket.objects.create(overlay="test", kind=Ticket.Kind.FIX)
        with pytest.raises(SystemExit):
            call_command("ticket", "fix-record-override", str(ticket.pk), "--reason", "  ")
        ticket.refresh_from_db()
        assert "fix_record_override" not in (ticket.extra or {})


class TestBulkCloseRetainsEveryLiveTicketGuard(TestCase):
    def test_a_live_member_keeps_the_whole_batch_open(self) -> None:
        for reason in (
            "expedited",
            "active",
            *[
                str(s)
                for s in (
                    Ticket.State.PLAN_RECORDED,
                    Ticket.State.CODED,
                    Ticket.State.TESTED,
                    Ticket.State.SELF_REVIEWED,
                    Ticket.State.PR_OPENED,
                    Ticket.State.REVIEW_REQUESTED,
                )
            ],
        ):
            with self.subTest(reason=reason):
                state = reason if reason not in {"expedited", "active"} else Ticket.State.WORK_STARTED
                held = Ticket.objects.create(overlay="test", state=state)
                if reason == "expedited":
                    admin_expedite(held)
                peer = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
                if reason == "active":
                    Task.objects.create(ticket=held, session=SessionFactory(), subject="still working", phase="coding")
                result = call_command("ticket", "bulk-close", "--ids", f"{held.pk},{peer.pk}")
                assert result["refused"] is True
                held.refresh_from_db()
                peer.refresh_from_db()
                assert held.state == state
                assert peer.state == Ticket.State.WORK_STARTED
