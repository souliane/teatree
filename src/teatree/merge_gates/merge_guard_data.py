"""Merge-guard data layer for DefaultOverlay.can_auto_merge.

Three things live here:

- ``MergeContext`` — immutable value object; carries all data guardrails need.
- ``MergeDataProvider`` — Protocol; lets tests inject a stub without the network.
- ``build_post_merge_dm`` — pure function; renders the Slack DM after a merge.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class MergeContext:
    """All data needed to evaluate the auto-merge guardrails."""

    mr_title: str
    mr_description: str
    target_branch: str
    repo_name: str
    ticket_review_state: str | None
    channel_name: str
    mr_url: str
    mr_iid: str
    has_blockers: bool
    head_sha: str = ""
    labels: tuple[str, ...] = ()
    approver_count: int = 0


class MergeDataProvider(Protocol):
    """Fetch merge context from GitLab / Teatree DB.

    The default live implementation calls the GitLab API; tests inject a stub.
    """

    def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
        """Return a fully-populated ``MergeContext`` for the given refs."""
        ...


def build_post_merge_dm(
    *,
    mr_url: str,
    mr_title: str,
    mr_iid: str,
    merged_by: str,
) -> str:
    """Render the Slack DM body sent after a successful auto-merge.

    Pure function — no I/O, no side effects.

    Args:
        mr_url:    Full GitLab URL of the merged MR.
        mr_title:  MR title as it appears in GitLab.
        mr_iid:    Internal project MR ID (for short reference).
        merged_by: Username or label of the actor that triggered the merge.

    Returns:
        A plain-text Slack message body.
    """
    return f"Merged !{mr_iid} — {mr_title}\n{mr_url}\nMerged by {merged_by}."
