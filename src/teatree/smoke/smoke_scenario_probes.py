"""The worker's answers to the smoke ticket's scenario rows, read from what the factory recorded, with no model."""

import datetime as dt

from django.utils import timezone

from teatree.box_probe.box_probe_rows import Row, State
from teatree.box_probe.critical_workflows import CHECK_PREFIX, critical_workflow_rows
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import ScannerFault, TaskAttempt
from teatree.forge_writer.probe.boundary import forge_writer_rows
from teatree.forge_writer.probe.rows import OWNER_POOL_CHECK
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED, ProbeResult
from teatree.smoke.worker_probes import RunContext

FAULT_WINDOW = dt.timedelta(hours=24)
_ON_BEHALF_ROWS = (f"{CHECK_PREFIX}on-behalf", OWNER_POOL_CHECK)
_LEASE_KINDS = (FailureKind.LEASE_LOST, FailureKind.LEASE_EXPIRED)
_PROBE_FIX = "Run `t3 teatree box probe` in the worker and fix the row it shows red."


def on_behalf_ready(_context: RunContext) -> ProbeResult:
    rows: dict[str, Row] = {row.check: row for row in (*critical_workflow_rows(), *forge_writer_rows())}
    found = [rows[name] for name in _ON_BEHALF_ROWS if name in rows]
    evidence = ", ".join(f"{row.check} {row.state}" for row in found) or "neither row was answered"
    if any(row.state is State.RED for row in found):
        return ProbeResult(FAILED, evidence, _PROBE_FIX)
    if len(found) < len(_ON_BEHALF_ROWS) or any(row.state is not State.OK for row in found):
        return ProbeResult(BLOCKED, evidence, _PROBE_FIX)
    return ProbeResult(WORKED, evidence)


def run_kept_its_lease(context: RunContext) -> ProbeResult:
    attempts = TaskAttempt.objects.filter(task__ticket=context.ticket, ended_at__isnull=False)
    ended, lost = attempts.count(), attempts.filter(failure_kind__in=_LEASE_KINDS).count()
    evidence = f"{ended} attempts ended, {lost} lost or outlived their lease"
    if lost:
        return ProbeResult(FAILED, evidence, "Read the lease of the failed attempts with `t3 teatree wip show`.")
    if not ended:
        return ProbeResult(BLOCKED, evidence, "The run recorded no ended attempt, so its leases were not tried.")
    return ProbeResult(WORKED, evidence)


def scanners_within_budget(_context: RunContext) -> ProbeResult:
    faults = list(ScannerFault.objects.recent_open(timezone.now() - FAULT_WINDOW).values_list("scanner", flat=True))
    evidence = f"{len(faults)} open scanner faults in the last 24 hours" + (f": {', '.join(faults)}" if faults else "")
    if faults:
        return ProbeResult(FAILED, evidence, "Read each fault with `t3 loop status` and shrink or fix that scan.")
    return ProbeResult(WORKED, evidence)
