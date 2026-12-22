"""Production I/O adapters for :class:`teatree.loop.scanners.pr_sweep.PrSweepScanner`.

The scanner core (decision ladder, signals) lives in ``pr_sweep``; this module
holds the side-effecting implementations of its injected ports — the
``call_command`` :class:`MergeKeystone`, the auto-review :class:`ReviewDispatcher`,
and the Slack :class:`MergeNotifier` (plus a null notifier). Splitting the adapters
out keeps the scanner module focused on logic and under the module-health LOC cap.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from teatree.loop.scanners.pr_sweep_types import CLEAR_PRESENT_UNUSABLE_REASON as _CLEAR_PRESENT_UNUSABLE_REASON
from teatree.loop.scanners.pr_sweep_types import CONTESTED_HOLD_REASON as _CONTESTED_HOLD_REASON
from teatree.loop.scanners.pr_sweep_types import HOLD_AT_HEAD_REASON as _HOLD_AT_HEAD_REASON
from teatree.loop.scanners.pr_sweep_types import MERGEABLE_AWAITING_REVIEW_REASON as _MERGEABLE_AWAITING_REVIEW_REASON
from teatree.loop.scanners.pr_sweep_types import NO_OWNING_TICKET_REASON as _NO_OWNING_TICKET_REASON

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.loop.scanners.pr_sweep_types import PrSummary


@dataclass(slots=True)
class CallCommandMergeKeystone:
    """Production :class:`MergeKeystone` — invokes ``call_command('ticket', 'merge', …)``."""

    loop_identity: str = "merge-loop"

    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        from django.core.management import call_command

        # Thread the standing substrate authorizer through as the same
        # ``--human-authorized`` an interactive substrate merge presents. Empty (the
        # default) reproduces the prior loop-driven merge exactly.
        result = call_command(
            "ticket", "merge", str(clear_id), loop_identity=self.loop_identity, human_authorized=human_authorized
        )
        if not isinstance(result, dict):
            return False, "", "ticket merge returned non-dict", "", ""
        merged = bool(result.get("merged"))
        merged_sha = str(result.get("merged_sha") or "")
        error = str(result.get("error") or "")
        escalation_kind = str(result.get("escalation_kind") or "")
        standing_delegation_by = str(result.get("standing_delegation_by") or "")
        return merged, merged_sha, error, escalation_kind, standing_delegation_by


@dataclass(slots=True)
class AutoReviewTaskDispatcher:
    """Production :class:`ReviewDispatcher` — records the dedup ledger + reviewing task."""

    #: The sweep arms only our own merge requests; a listed bot's (Renovate) is not ours.
    own_merge_request: bool = True

    def enqueue(self, *, slug: str, pr_id: int, head_sha: str, pr_url: str, overlay: str) -> bool:
        from teatree.core.review.review_arming import ReviewArm, arm_review

        arm = ReviewArm(slug, pr_id, head_sha, pr_url, overlay, own_merge_request=self.own_merge_request)
        return arm_review(arm) is not None


#: Flag reasons the owner is DM'd about instead of only logged — a condition no further
#: tick can clear on its own. The BotPing ledger still caps each at one DM per ``(repo,
#: PR, reason)``, so escalating stays one message.
OWNER_ESCALATION_FLAG_REASONS: frozenset[str] = frozenset(
    {
        _CLEAR_PRESENT_UNUSABLE_REASON,
        _CONTESTED_HOLD_REASON,
        _HOLD_AT_HEAD_REASON,
        _NO_OWNING_TICKET_REASON,
    }
)

_HELD_REMEDY = "the auto-merge is refused; push a fix and get the new head reviewed"

_FLAG_TEXTS: dict[str, str] = {
    _MERGEABLE_AWAITING_REVIEW_REASON: "mergeable, ready to request review",
    _CLEAR_PRESENT_UNUSABLE_REASON: (
        "a CLEAR exists for this PR but does not authorise its live head — re-issue at the current SHA"
    ),
    _CONTESTED_HOLD_REASON: (
        f"two cold reviews disagree at this PR's live head — a HOLD remains active at this head, so {_HELD_REMEDY}"
    ),
    _HOLD_AT_HEAD_REASON: (
        f"a cold review returned HOLD at this PR's live head and it remains active at this head, so {_HELD_REMEDY}"
    ),
    _NO_OWNING_TICKET_REASON: (
        "no ticket owns this PR, so no merge gate binds: `worktree adopt <checkout>` or `ticket clear`"
    ),
}


@dataclass(slots=True)
class SlackMergeNotifier:
    """Route merge announcements + flag signals through the notify-relevance policy.

    :meth:`announce` is an ADMIN_DELIVERY (a PR merged) — DM'd exactly once per
    merge via the :class:`~teatree.core.models.BotPing` idempotency ledger keyed
    on the merged SHA. :meth:`flag` is INTERNAL by default (the loop re-flags every
    un-reviewed PR each ~5-minute tick) — logged only, never DM'd, so re-flagging
    the same stuck PR forever can never spam the owner. This replaces the former
    raw ``backend.post_message`` bypass that DM'd on every tick per open PR.

    :data:`OWNER_ESCALATION_FLAG_REASONS` names the flags that must not stay
    log-only: a condition nothing in the loop can clear on its own needs the owner,
    and the ledger still caps it at one DM per ``(repo, PR, reason)``.
    """

    backend: object
    user_id: str = ""

    def announce(self, pr: "PrSummary", *, merged_sha: str) -> None:
        from teatree.core.modelkit.notify_policy import NotifyAudience
        from teatree.core.models.owner_card_subject import merge_request_link, merge_request_subject
        from teatree.core.notify import NotifyKind, notify_user

        named = merge_request_subject(pr.url or merge_request_link(f"{pr.slug}!{pr.number}"), pr.title).link()
        notify_user(
            f"Merged {named} in {pr.slug.rpartition('/')[2]}.",
            kind=NotifyKind.INFO,
            idempotency_key=f"merge-announce:{pr.slug}#{pr.number}:{merged_sha}",
            audience=NotifyAudience.ADMIN_DELIVERY,
            backend=cast("MessagingBackend", self.backend) if self.backend is not None else None,
            user_id=self.user_id or None,
        )

    def flag(self, *, slug: str, pr_id: int, reason: str, url: str, detail: str = "") -> None:  # noqa: PLR6301 — instance method satisfies the injected MergeNotifier Protocol (mirrors sibling adapters).
        from teatree.core.modelkit.notify_policy import NotifyAudience
        from teatree.core.models.owner_card_subject import merge_request_link, merge_request_subject
        from teatree.core.notify import NotifyKind, notify_user

        target = merge_request_subject(url or merge_request_link(f"{slug}!{pr_id}")).link()
        suffix = f" ({detail})" if detail else ""
        text = _FLAG_TEXTS.get(reason, f"flag ({reason})") + f" {target}{suffix}"
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=f"pr-sweep-flag:{slug}#{pr_id}:{reason}",
            audience=(
                NotifyAudience.ADMIN_ESCALATION if reason in OWNER_ESCALATION_FLAG_REASONS else NotifyAudience.INTERNAL
            ),
        )


@dataclass(slots=True)
class NullMergeNotifier:
    """No-op notifier — used when Slack is not configured for the overlay."""

    calls: list[tuple[str, int, str]] = field(default_factory=list)
    flag_calls: list[tuple[str, int, str, str]] = field(default_factory=list)
    flag_details: list[str] = field(default_factory=list)

    def announce(self, pr: "PrSummary", *, merged_sha: str) -> None:
        self.calls.append((pr.slug, pr.number, merged_sha))

    def flag(self, *, slug: str, pr_id: int, reason: str, url: str, detail: str = "") -> None:
        self.flag_calls.append((slug, pr_id, reason, url))
        self.flag_details.append(detail)
