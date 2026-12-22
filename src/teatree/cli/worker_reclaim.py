"""The worker-venue reclaim invoked by deploy before it builds an image."""

import time

from teatree.utils.django_bootstrap import ensure_django


def run_reclaim(*, budget_seconds: int) -> tuple[str, ...]:
    ensure_django()

    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
    from teatree.loop.mechanical_artifacts import sweep_artifacts
    from teatree.loop.mechanical_resources import free_resources
    from teatree.loop.scanners.resource_pressure import measure_resources

    started = time.monotonic()
    reading = measure_resources()
    free_gb = reading.disk_free_gb if not reading.disk_probe_degraded else None
    free_resources({"free_gb": free_gb, "resource": "disk", "budget_seconds": min(budget_seconds / 2, 45)})
    remaining = budget_seconds - (time.monotonic() - started)
    if remaining > 0:
        sweep_artifacts({"free_gb": free_gb, "budget_seconds": remaining})
    marker = ResourcePressureMarker.load()
    return tuple(line for line in (marker.last_plan, marker.last_artifact_plan) if line)
