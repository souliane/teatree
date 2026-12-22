"""The checkout an agent run works in, from what its pod was given: a run's pod has no control database to ask."""

from teatree.core import overlay_loader
from teatree.core.models import Worktree


def worktree_of_this_run(cwd: str) -> Worktree | None:
    """The run's own checkout that holds *cwd*; ``None`` outside a run, and in a folder of none of its checkouts."""
    for overlay in overlay_loader.get_all_overlays().values():
        if (sandbox := overlay.agent_sandbox) is not None and (own := sandbox.worktree_in_run(cwd)) is not None:
            return own
    return None
