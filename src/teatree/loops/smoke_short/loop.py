"""Smoke-short mini-loop: its daily row runs the short smoke tier of every overlay that answers the hook."""

from typing import TYPE_CHECKING

from teatree.core.connector_keys import Connector
from teatree.loops.base import LoopDeterminism, LoopReach, MiniLoop

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends
    from teatree.loop.job_identity import _ScannerJob


def _build_jobs(*, backends: "list[OverlayBackends] | None" = None, **_: object) -> "list[_ScannerJob]":
    from teatree.loop.job_identity import _ScannerJob

    return [
        _ScannerJob(scanner=scanner, overlay=backend.name)
        for backend in backends or []
        if backend.overlay is not None and backend.overlay.scheduled_smoke is not None
        for scanner in backend.overlay.scheduled_smoke(backend)
    ]


MINI_LOOP = MiniLoop(
    name="smoke_short",
    default_cadence_seconds=86400,
    build_jobs=_build_jobs,
    declared_reach=frozenset({LoopReach.EGRESS}),
    determinism=LoopDeterminism.DETERMINISTIC,
    connectors=frozenset({Connector.FORGE}),
)
