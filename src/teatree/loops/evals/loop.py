"""Evals mini-loop: one daily row; the queued task runs the full baseline on Mondays and the smoke otherwise."""

from typing import TYPE_CHECKING

from teatree.loops.base import LoopDeterminism, LoopReach, MiniLoop

if TYPE_CHECKING:
    from teatree.loop.job_identity import _ScannerJob

EVALS_LOOP_NAME = "evals"


def _paid_route_open() -> bool:
    from teatree.agents.credential_policy import metered_route_allowed
    from teatree.config import get_effective_settings

    return metered_route_allowed(get_effective_settings())


def _build_jobs(**_: object) -> "list[_ScannerJob]":
    from teatree.loop.global_scanner_factories import _active_overlay_anchor
    from teatree.loop.job_identity import _ScannerJob
    from teatree.loop.scanners.evals import EvalsScanner

    return [
        _ScannerJob(
            scanner=EvalsScanner(overlay_name=_active_overlay_anchor() or "", paid_route_open=_paid_route_open),
            overlay="",
        )
    ]


MINI_LOOP = MiniLoop(
    name=EVALS_LOOP_NAME,
    default_cadence_seconds=86400,
    build_jobs=_build_jobs,
    declared_reach=frozenset({LoopReach.EGRESS}),
    determinism=LoopDeterminism.AI,
    connectors=frozenset(),
)
