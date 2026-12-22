"""Before a review thread resolves: whether the e2e gate holds a merge that stays armed at the live head."""

from teatree.core.merge.second_opinion_gate import registered_overlays


class ArmedMergeUnreadableError(RuntimeError):
    """Whether the request is armed to merge, or what the e2e gate says of it, could not be read."""


def release_armed_merge(url: str) -> str:
    """Why the instance's e2e gate holds a merge that stays armed on *url*, else ``""``."""
    hook = next(filter(None, (overlay.armed_merge for overlay in registered_overlays())), None)
    return "" if hook is None else str(hook(url))
