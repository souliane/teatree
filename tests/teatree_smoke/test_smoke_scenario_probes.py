"""The scenario rows of the smoke ticket, filled by the worker through the follow-up's own table."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.box_probe.box_probe_rows import Row, State
from teatree.core.modelkit.task_failure_taxonomy import LEASE_EXPIRED_PREFIX
from teatree.core.models import ScannerFault, Session, Task, TaskAttempt, Ticket
from teatree.forge_writer.probe.rows import OWNER_POOL_CHECK
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke import smoke_scenario_probes
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED
from teatree.smoke.smoke_scenario_checks import ON_BEHALF, RUN_LEASE, SCANNER_BUDGETS
from teatree.smoke.worker_probes import RunContext

pytestmark = pytest.mark.django_db


def _context() -> RunContext:
    return RunContext(Ticket.objects.create(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR), {})


def _attempt(context: RunContext, error: str = "") -> None:
    session = Session.objects.create(ticket=context.ticket, agent_id="coding")
    task = Task.objects.create(ticket=context.ticket, session=session, phase="coding", status=Task.Status.COMPLETED)
    TaskAttempt.objects.create(task=task, exit_code=0, ended_at=timezone.now(), error=error)


class TestTheRunKeptItsLease:
    def test_an_attempt_that_lost_its_lease_fails_the_row(self) -> None:
        context = _context()
        _attempt(context)
        _attempt(context, f"{LEASE_EXPIRED_PREFIX}the worker stopped renewing it")

        result = WORKER_CHECKS[RUN_LEASE](context)

        assert (result.result, result.evidence) == (FAILED, "2 attempts ended, 1 lost or outlived their lease")

    def test_ended_attempts_that_kept_their_lease_work_and_none_at_all_is_blocked(self) -> None:
        context = _context()
        assert WORKER_CHECKS[RUN_LEASE](context).result == BLOCKED

        _attempt(context)

        assert WORKER_CHECKS[RUN_LEASE](context).result == WORKED


class TestTheScannersStayedInsideTheirBudgets:
    def test_an_open_fault_fails_the_row_and_names_the_scanner_while_a_healed_or_old_one_does_not(self) -> None:
        ScannerFault.objects.record_failure("t3-teatree:factory_merge_sweep", "BudgetExceeded", "ran past its budget")
        ScannerFault.objects.create(scanner="old", error_class="X", last_failed_at=timezone.now() - timedelta(days=2))

        failed = WORKER_CHECKS[SCANNER_BUDGETS](_context())
        ScannerFault.objects.heal("t3-teatree:factory_merge_sweep")
        healed = WORKER_CHECKS[SCANNER_BUDGETS](_context())

        assert failed.result == FAILED
        assert "factory_merge_sweep" in failed.evidence
        assert "old" not in failed.evidence
        assert healed.result == WORKED


class TestActingInAnAdminsName:
    @pytest.mark.parametrize(
        ("critical", "pool", "expected"),
        [
            (State.OK, State.OK, WORKED),
            (State.RED, State.OK, FAILED),
            (State.OK, State.RED, FAILED),
            (State.WARN, State.OK, BLOCKED),
            (State.OK, None, BLOCKED),
        ],
    )
    def test_the_row_follows_the_on_behalf_and_owner_pool_rows(
        self, critical: State, pool: State | None, expected: str
    ) -> None:
        writer = [Row(OWNER_POOL_CHECK, pool, "pool")] if pool is not None else []
        with (
            patch.object(
                smoke_scenario_probes,
                "critical_workflow_rows",
                return_value=[Row("critical:on-behalf", critical, "detail")],
            ),
            patch.object(smoke_scenario_probes, "forge_writer_rows", return_value=writer),
        ):
            result = WORKER_CHECKS[ON_BEHALF](_context())

        assert result.result == expected
