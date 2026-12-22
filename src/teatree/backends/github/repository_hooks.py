"""A GitHub repository hook that delivers the events the receiver takes, signed, to the receiver alone.

The hook is created through the one guarded write entry, whose policy refuses any other address or shape; an
existing hook to the receiver is left as it is, so a run never repoints or removes someone else's hook.
"""

from teatree.backends.github.api import api_get_paginated, api_write
from teatree.core.intake.github_events import HOOK_EVENTS
from teatree.types import RawAPIDict


def _delivers_to(hook: RawAPIDict, url: str) -> bool:
    config = hook.get("config")
    return isinstance(config, dict) and config.get("url") == url


def ensure_repository_hook(repo: str, *, url: str, secret: str, token: str, dry_run: bool = False) -> str:
    """Make *repo* deliver the taken events to *url*, signed with *secret*; says what it did."""
    hooks = api_get_paginated(f"repos/{repo}/hooks?per_page=100", token=token, strict=True)
    if any(_delivers_to(hook, url) for hook in hooks):
        return "present"
    if not dry_run:
        config = {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"}
        payload = {"name": "web", "active": True, "events": sorted(HOOK_EVENTS), "config": config}
        api_write(f"repos/{repo}/hooks", payload, method="POST", token=token)
    return "created"
