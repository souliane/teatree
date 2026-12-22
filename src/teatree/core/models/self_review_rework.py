"""What a held code review orders of the coding round: what to fix, what to check first, and what to leave alone."""

from typing import TYPE_CHECKING

from teatree.core.models.check_first import CHECK_FIRST_HEADING, numbered
from teatree.core.models.finding_standard import is_blocking

if TYPE_CHECKING:
    from collections.abc import Collection

    from teatree.core.models.self_review import HeldFinding, SelfReview


def rework_lines(review: "SelfReview", open_nits: "Collection[HeldFinding]", *, budget: int) -> list[str]:
    """One block per blocking finding, per code nit still open, then per point to check, in *budget* characters."""
    to_fix = [held for held in review.findings if is_blocking(held.finding) or held in open_nits]
    to_check = [held for held in review.findings if held.finding.unproved_blocker]
    if not to_fix and not to_check:
        return [f"- no finding to fix returned; read reviewing task {review.task_pk}'s result"]
    blocks = [held.render() for held in to_fix]
    if to_check:
        first, *others = numbered(held.render() for held in to_check)
        blocks += [f"{CHECK_FIRST_HEADING}\n{first}", *others]
    lines: list[str] = []
    for index, block in enumerate(blocks):
        budget -= len(block) + 1
        if budget < 0:
            lines.append(
                f"- {len(blocks) - index} more finding(s) elided; read reviewing task {review.task_pk}'s result"
            )
            break
        lines.append(block)
    if left := len(review.findings) - len(to_fix) - len(to_check):
        lines.append(f"- {left} other finding(s) are left out of this fix: change no code for them")
    return lines
