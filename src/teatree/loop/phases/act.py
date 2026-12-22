"""``act_phase`` — turn collected signals into actions and run them.

Link the open merge requests the scan listed to their tickets, dispatch the tick's signals
into actions, fold the merge sweep's outcomes into the consecutive-skip ledger (so a PR
skipped N passes running is announced instead of silently held), compare the failing checks ACROSS the open PR set (so a
mutually-blocking red set no per-PR view can see is announced once), run the inline
mechanical handlers (ticket completions, orphan reaps) so the about-to-render
statusline reflects post-transition state, persist ``kind="agent"`` actions into
the Ticket + Task dispatch queue, and record what each open own merge request's tick decided.
Mechanical and persist errors land on ``report.errors`` — they never abort the tick.
"""

import logging
from typing import TYPE_CHECKING

from django.db import DatabaseError

from teatree.loop.dispatch import dispatch
from teatree.loop.manual_pr_reconcile import reconcile_manual_prs
from teatree.loop.own_mr_status import record_own_mr_status
from teatree.loop.pr_sweep_skip_surface import record_sweep_outcomes
from teatree.loop.red_set_surface import record_red_set
from teatree.loop.tick_recovery import _execute_mechanical, _persist_agent_dispatches
from teatree.loop.unaudited_merge_alert import record_unaudited_merges

if TYPE_CHECKING:
    from teatree.loop.scanners.base import ScanSignal
    from teatree.loop.tick import TickReport

logger = logging.getLogger(__name__)


def act_phase(report: "TickReport") -> None:
    reconcile_scanned_prs(report.signals)
    report.actions = dispatch(report.signals, errors=report.errors)
    record_sweep_outcomes(report.signals, errors=report.errors)
    record_red_set(report.signals)
    record_unaudited_merges(report.signals)
    _execute_mechanical(report)
    _persist_agent_dispatches(report)
    _record_own_mr_status(report)


def reconcile_scanned_prs(signals: "list[ScanSignal]") -> None:
    """Link the listed open merge requests before any handler acts on them."""
    try:
        reconcile_manual_prs(signals)
    except (DatabaseError, ValueError):
        logger.exception("Could not collect the open merge requests to reconcile")


def _record_own_mr_status(report: "TickReport") -> None:
    try:
        record_own_mr_status(report.signals)
    except (DatabaseError, ValueError) as exc:
        logger.exception("Recording the own merge request status failed")
        report.errors["own_mr_status"] = f"{type(exc).__name__}: {exc}"
