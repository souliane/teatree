"""Which tree a returned review verdict binds to, and when it binds to none.

A verdict is recorded at the head the landed-work guard
(:func:`~teatree.core.models.phase_landing.phase_landing_evidence`) reads, so the head the
reviewer asserts and the head the recorder writes at have to be the same fact. The branch
can advance during a review, so the assertion is measured against BOTH heads the PR can
honestly present: the tree the review was dispatched for, and the tree it points at now.
Anything else is still refused, which is the whole guard — a reviewer that judged neither
is a finding, not a tree to vouch for.
"""

from dataclasses import dataclass

from teatree.core.modelkit.task_failure_taxonomy import HEAD_SUPERSEDED_PREFIX, OUTAGE_PREFIX
from teatree.core.review.live_head import LiveHeadProbe, live_head_at
from teatree.git_sha import is_commit_prefix, is_full_git_sha
from teatree.utils.pr_ref import PrRef


@dataclass(frozen=True, slots=True)
class HeadBinding:
    """The head a returned verdict binds to, or the refusal that stops it binding at all.

    ``superseded`` is the one refusal the REVIEWER could not have avoided: the branch moved
    while it worked, so its claim is spent rather than retried at a tree the PR left behind.
    """

    head: str = ""
    error: str = ""
    superseded: bool = False
    retry_head: str = ""


def resolve_verdict_head(
    *,
    asserted: str,
    dispatch_head: str,
    pr: PrRef,
    read_live_head: LiveHeadProbe | None = None,
) -> HeadBinding:
    """Bind a returned ``reviewed_sha`` to the tree it vouches for, or refuse it.

    The dispatch head binds without touching the forge, so the common path costs no
    round trip. Only an assertion that does NOT match it asks what the PR points at now.

    An OMITTED head is refused: treating silence as agreement enforced the rule
    only against reviewers that disclose a head, so one that said nothing got ``merge_safe``
    recorded with no check performed at all.
    """
    probe = read_live_head or live_head_at
    claimed = asserted.strip().lower()
    # Bound verbatim, compared case-folded: the bound head is re-compared against the
    # source spelling, so a fold would read an unmoved head as a rebind.
    pinned = dispatch_head.strip()
    expected = f"the head this review was dispatched for ({dispatch_head})" if pinned else _live_head_of(pr)
    if not claimed:
        return HeadBinding(
            error=(
                f"review verdict omits reviewed_sha — the head it bound to is undisclosed, so nothing "
                f"was checked against {expected}; the verdict is not recorded. Return that full 40-char "
                "head, which your brief named"
            ),
        )
    if is_full_git_sha(pinned.lower()) and is_commit_prefix(claimed, pinned):
        return HeadBinding(head=pinned)

    live = probe(slug=pr.slug, pr_id=pr.pr_id, host_kind=pr.host_kind)
    current = live.sha.strip()
    if live.unreadable or not is_full_git_sha(current.lower()):
        return HeadBinding(
            error=(
                f"{OUTAGE_PREFIX} review verdict reviewed_sha {asserted!r} is not {expected}, "
                f"and the forge could not confirm what {pr.slug}#{pr.pr_id} points at now — "
                "the verdict is not recorded. Retry the read; the claim is untouched"
            ),
        )
    if is_commit_prefix(claimed, current):
        return HeadBinding(head=current)
    if not is_commit_prefix(pinned, current):
        return HeadBinding(
            error=_moved_head_refusal(asserted, pinned=pinned, current=current, pr=pr),
            superseded=True,
            retry_head=current,
        )
    return HeadBinding(
        error=(
            f"review verdict reviewed_sha {asserted!r} is not {expected} — a reviewer that judged a "
            f"different tree than the one it was dispatched for is itself a finding; the verdict is not recorded"
        ),
        retry_head=current,
    )


def _live_head_of(pr: PrRef) -> str:
    return f"the head {pr.slug}#{pr.pr_id} points at"


def _moved_head_refusal(asserted: str, *, pinned: str, current: str, pr: PrRef) -> str:
    if pinned:
        return (
            f"{HEAD_SUPERSEDED_PREFIX}{pr.slug}#{pr.pr_id} advanced from {pinned[:8]} to "
            f"{current[:8]} while this review ran, and the reviewer judged {asserted[:8]} — "
            f"neither tree. The verdict is not recorded; review is re-armed at the new head"
        )
    return (
        f"{HEAD_SUPERSEDED_PREFIX}{pr.slug}#{pr.pr_id} points at {current[:8]}, not the {asserted[:8]} the "
        f"reviewer judged. The verdict is not recorded; review is re-armed at the live head"
    )


__all__ = ["HeadBinding", "resolve_verdict_head"]
