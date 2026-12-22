import contextlib
import functools
import logging
import time
from typing import Protocol

from teatree.core.overlay_loader import get_overlay
from teatree.seam_default import overlay_settings, repos
from teatree.seam_default.credentials import FACTORY_OVERLAY

logger = logging.getLogger(__name__)
_TICK_SECONDS = 120


class _Slack(Protocol):
    def resolve_usergroup_id(self, handle: str) -> str: ...


def review_group_covers(channel_id: str) -> bool:
    """Whether the review group reviews in *channel_id*: only the review channel's threads belong to it."""
    return bool(channel_id) and channel_id == repos.declared_repos().review_channel.channel_id


def review_group_mention(overlay: str, slack: _Slack, channel_id: str) -> str:
    if overlay != FACTORY_OVERLAY or not review_group_covers(channel_id):
        return ""
    config = get_overlay(overlay).config
    handle = getattr(config, "review_nag_group_handle", overlay_settings.REVIEW_NAG_GROUP_HANDLE)
    if group_id := _group_id(slack, handle, int(time.monotonic() // _TICK_SECONDS)):
        return f"<!subteam^{group_id}>"
    configured = getattr(config, "review_nag_fallback_mention", overlay_settings.REVIEW_NAG_FALLBACK_MENTION)
    if configured.startswith("S"):
        return f"<!subteam^{configured}>"
    if configured.startswith(("U", "W")):
        return f"<@{configured}>"
    return ""


# Each scanner holds its own backend object, so one tick keeps one outcome per backend.
@functools.lru_cache(maxsize=8)
def _group_id(slack: _Slack, handle: str, _tick: int) -> str:
    group_id = ""
    with contextlib.suppress(Exception):
        group_id = slack.resolve_usergroup_id(handle)
    if not group_id:
        logger.warning("review nag: handle %r did not resolve; the configured fallback mention is used instead", handle)
    return group_id
