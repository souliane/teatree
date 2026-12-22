"""The one rule for whether a forge branch still holds work: a change no merged request carried to the target.

A squash merge from a sibling branch leaves this branch's commits unmerged and its tip unmatched, so the proof
asks which requests carried each commit rather than which request ended at the tip.
"""

from collections.abc import Callable, Iterable

MERGE_PARENTS = 2


def branch_shipped(commits_ahead: Iterable[tuple[str, int]], carried: Callable[[str], bool]) -> bool:
    """*commits_ahead* as ``(sha, parent count)``; merge commits carry no change of their own."""
    return all(carried(sha) for sha, parents in commits_ahead if parents < MERGE_PARENTS)
