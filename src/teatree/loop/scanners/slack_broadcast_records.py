"""What a review-channel message leaves on record: the nag's review-request rows, and the asks naming the person."""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from teatree.core import overlay_loader
from teatree.core.models import ReviewAssignment
from teatree.core.review.review_exclusion import exclusion_reason
from teatree.core.self_forge_identities import ForgeLogins, MergeRequestAuthor
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.loop.scanners.review_channel_assignments import ChannelAsk

if TYPE_CHECKING:
    from teatree.loop.scanners.slack_broadcasts import MrState


def seed_review_request_posts(
    *,
    channel: str,
    ts: str,
    states: "Sequence[MrState]",
    owner_identities: Sequence[str],
    overlay: str,
) -> None:
    """Seed a ``ReviewRequestPost`` for every open MR of ours in a broadcast, so the review nag walks it too.

    Idempotent on ``mr_url`` via ``record_review_request_post``: a re-scan refreshes the channel/thread reference but
    preserves ``last_nag_at``, ``nag_count`` and ``done_at`` so the nag state is not reset. Merged URLs are skipped.
    """
    for state in states:
        if state.merged:
            continue
        if not MergeRequestAuthor.who_wrote(
            state.url, state.author_username, login=ForgeLogins(aliases=tuple(owner_identities)), overlay=overlay
        ).ours:
            continue
        record_review_request_post(mr_url=state.url, slack_channel_id=channel, slack_thread_ts=ts, overlay=overlay)


def record_person_asks(ask: ChannelAsk, states: "Sequence[MrState]", *, ours: "Callable[[MrState], bool]") -> None:
    """A message naming the person asks them to review its open colleague merge requests, as a hand-over does.

    One the instance leaves alone (a pin or release request, or one whose source branch was not read) is not asked here.
    """
    overlay = overlay_loader.get_all_overlays().get(ask.overlay)
    for state in states:
        if state.merged or ours(state) or exclusion_reason(overlay, state.url, state.forge_facts):
            continue
        if (intent := ask.intent(state.url)) is not None:
            ReviewAssignment.record(intent)
