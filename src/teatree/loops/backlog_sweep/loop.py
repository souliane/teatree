"""Backlog-sweep mini-loop — the daily backlog work: grouping, dead-issue closing and triage.

Global (non-overlay) loop. This row plus the active preset are the single switch for its three
duties; it seeds ``enabled = false`` and contributes nothing until an operator turns it on.

- Grouping groups aggressively, closes nothing for real, and always asks before it retires a row.
  A dream pass that leaves gaps pending nudges it early through :func:`nudge_for_dream_gaps`.
- Each overlay's ``Domain.ISSUE_DISPOSITION`` slice auto-closes high-confidence DEAD issues with an
  audit-trail comment, bounded per tick; it cannot enqueue work or merge.
- Each overlay's ``Domain.TRIAGE_ASSESSOR`` slice queues a ``triage_assessing`` task behind its own
  24-hour cadence and raises one owner card per recommendation; nothing acts without the answer.

The grouping and triage scanners each emit a queued task or a named reason on every path, so the
loop counts as silent only when both are.
"""

from typing import TYPE_CHECKING

from teatree.core.connector_keys import Connector
from teatree.loops.base import LoopDeterminism, LoopReach, MiniLoop

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends
    from teatree.loop.job_identity import _ScannerJob


def _build_jobs(
    *,
    backends: "list[OverlayBackends] | None" = None,
    **_: object,
) -> "list[_ScannerJob]":
    from teatree.loop.domain_jobs import jobs_for_domain
    from teatree.loop.global_scanner_factories import _backlog_sweep_scanner
    from teatree.loop.job_identity import Domain, _ScannerJob

    scanner = _backlog_sweep_scanner()
    jobs: list[_ScannerJob] = [_ScannerJob(scanner=scanner, overlay="")] if scanner is not None else []
    if backends:
        all_backends = tuple(backends)
        for backend in backends:
            for domain in (Domain.ISSUE_DISPOSITION, Domain.TRIAGE_ASSESSOR):
                jobs.extend(jobs_for_domain(domain, backend, all_backends=all_backends))
    return jobs


def nudge_for_dream_gaps() -> bool:
    """Queue a sweep for the gaps a dream pass just left pending, when this loop admits work."""
    from teatree.loop.global_scanner_factories import _backlog_sweep_scanner
    from teatree.loops.enable_verdict import loop_admits

    if not loop_admits("backlog_sweep"):
        return False
    scanner = _backlog_sweep_scanner()
    return scanner is not None and any(signal.payload.get("task_id") for signal in scanner.scan_dream_gaps())


MINI_LOOP = MiniLoop(
    name="backlog_sweep",
    default_cadence_seconds=86400,  # the sweep cadence itself — daily, with no inner gate
    build_jobs=_build_jobs,
    declared_reach=frozenset({LoopReach.INGRESS, LoopReach.COLLEAGUE}),
    determinism=LoopDeterminism.AI,
    connectors=frozenset({Connector.FORGE}),
)
