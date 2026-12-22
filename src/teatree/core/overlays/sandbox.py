"""The agent sandbox an installed overlay offers: what starts work in run pods, or ``None`` where no overlay does."""

from typing import Any

from teatree.core.overlay_loader import get_all_overlays


def sandbox() -> Any:  # noqa: ANN401 — an instance package's own class, which core does not import
    return next((s for o in get_all_overlays().values() if (s := o.agent_sandbox)), None)
