"""Disk/RAM reclamation and artifact eviction share the resource loop's cadence.

The registry floor lets each scanner apply its own cadence; artifact eviction
runs independently of pressure because it only deletes reconstructible outputs.
"""

from typing import TYPE_CHECKING

from teatree.loops.base import LoopDeterminism, MiniLoop

if TYPE_CHECKING:
    from teatree.loop.job_identity import _ScannerJob

_REGISTRY_CADENCE_FLOOR = 60


def _build_jobs(**_: object) -> "list[_ScannerJob]":
    from teatree.loop.global_scanner_factories import _artifact_eviction_scanner, _resource_pressure_scanner
    from teatree.loop.job_identity import _ScannerJob

    built = (_resource_pressure_scanner(), _artifact_eviction_scanner())
    return [_ScannerJob(scanner=scanner, overlay="") for scanner in built if scanner is not None]


MINI_LOOP = MiniLoop(
    name="resource_pressure",
    default_cadence_seconds=_REGISTRY_CADENCE_FLOOR,
    cadence_is_floor=True,
    build_jobs=_build_jobs,
    declared_reach=frozenset(),
    determinism=LoopDeterminism.DETERMINISTIC,
    connectors=frozenset(),
)
