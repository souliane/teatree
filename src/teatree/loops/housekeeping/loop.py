"""Housekeeping mini-loop — main clone, override watch, the undecided gates, the owner-DM sweep and the ratchet read.

The override watch and the undecided gates exist because the doctor has no hands: it reports, and
nothing converts a report into work. These turn a standing finding into one deduped question the
owner can answer. Token-outage keeps the model-free ratchet and authoritative PR-fact reads.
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
    """Wire global deterministic fact reads and each overlay's main-clone slice.

    The global jobs (``overlay=""``) are about this box rather than any one overlay's tracked
    work — the owner's standing loop overrides and the shipped gates nobody has decided
    about — so they are built directly here, not via the per-overlay seam. The per-overlay
    pull-main-clone scanner is owned by ``Domain.HOUSEKEEPING``.
    """
    from teatree.core.mode_resolution import resolve_active_mode
    from teatree.core.models.loop_preset import TOKEN_OUTAGE_PRESET
    from teatree.loop.domain_jobs import jobs_for_domain
    from teatree.loop.global_scanner_factories import _ratchet_staleness_scanner
    from teatree.loop.job_identity import Domain, _ScannerJob
    from teatree.loop.scanners.dead_worktree_rows import DeadWorktreeRowScanner
    from teatree.loop.scanners.dm_sweep import DmSweepScanner
    from teatree.loop.scanners.inert_gate_questions import InertGateQuestionScanner
    from teatree.loop.scanners.override_lift import OverrideLiftScanner
    from teatree.loop.scanners.parked_ticket_question import ParkedTicketQuestionScanner

    ratchet = _ratchet_staleness_scanner()
    ratchet_jobs = [_ScannerJob(scanner=ratchet, overlay="")] if ratchet is not None else []
    if resolve_active_mode().name == TOKEN_OUTAGE_PRESET:
        from teatree.loop.domain_optional_scanner_jobs import _housekeeping_jobs_for_overlay

        return [
            *ratchet_jobs,
            *(job for backend in backends or [] for job in _housekeeping_jobs_for_overlay(backend, facts_only=True)),
        ]
    jobs: list[_ScannerJob] = [
        *ratchet_jobs,
        _ScannerJob(scanner=DmSweepScanner(), overlay=""),
        _ScannerJob(scanner=OverrideLiftScanner(), overlay=""),
        _ScannerJob(scanner=InertGateQuestionScanner(), overlay=""),
        _ScannerJob(scanner=ParkedTicketQuestionScanner(), overlay=""),
        _ScannerJob(scanner=DeadWorktreeRowScanner(), overlay=""),
    ]
    if backends:
        all_backends = tuple(backends)
        for backend in backends:
            jobs.extend(jobs_for_domain(Domain.HOUSEKEEPING, backend, all_backends=all_backends))
    return jobs


MINI_LOOP = MiniLoop(
    name="housekeeping",
    default_cadence_seconds=3600,  # 1h — git pulls are not user-visible
    build_jobs=_build_jobs,
    declared_reach=frozenset({LoopReach.INGRESS, LoopReach.COLLEAGUE}),
    determinism=LoopDeterminism.DETERMINISTIC,
    connectors=frozenset({Connector.FORGE}),
)
