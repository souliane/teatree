"""Sizing the eligible artifacts, largest first, inside the pass's cap and its time budget."""

import time
from dataclasses import dataclass
from pathlib import Path

from teatree.core.cleanup.disk_usage import dir_size_bytes

#: How many artifacts one pass may evict. A bound on the blast radius, not a coverage
#: claim — the count dropped is reported.
MAX_EVICTIONS_PER_PASS = 50

#: How many eligible artifacts one pass may SIZE. Sizing is an ``os.walk`` per candidate
#: over trees reaching 100k inodes, and it runs INLINE in the tick beside the pressure
#: measurement and the intake sizing on the same mini-loop. Ordering the whole eligible
#: set by size would pay for a walk of every candidate it defers as well. Unreadable
#: identities do not spend a sizing slot. The prefix is alphabetical, NOT a sample of the
#: biggest — on a box with more eligible artifacts than this bound, the largest one is
#: likely outside it and waits for a later pass. What makes that acceptable is that the
#: ordering is deterministic and the backlog drains: what a pass evicts leaves the
#: eligible set, so the next pass reaches further in.
MAX_SIZED_PER_PASS = 200


@dataclass(frozen=True, slots=True)
class ArtifactCandidate:
    """One dormant build artifact and what removing it would return."""

    artifact: Path
    checkout: Path
    size_bytes: int
    artifact_identity: tuple[int, int, int] | None = None
    checkout_identity: tuple[int, int, int] | None = None


def path_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        value = path.lstat()
    except OSError:
        return None
    return value.st_dev, value.st_ino, value.st_mode


def largest_first(
    eligible: list[tuple[Path, Path]], *, deadline: float | None, keep_order: bool = False
) -> tuple[tuple[ArtifactCandidate, ...], list[str]]:
    """Spend the cap's budget on the biggest of a BOUNDED prefix, and say what that deferred.

    First-come selection over several names across many checkouts lets one pass spend
    its whole budget on kilobyte candidates while the multi-gigabyte ones are deferred.
    So the accepted set is size-ordered — but ordering the WHOLE eligible set means
    sizing every candidate the pass is about to defer, and sizing is the expensive part
    (see :data:`MAX_SIZED_PER_PASS`).

    The prefix is ALPHABETICAL, so "the biggest" means the biggest of that prefix rather
    than of the box: past the sizing bound the largest artifact waits for a later pass.
    Determinism is what makes that drain rather than churn — the same prefix is sized each
    pass, the evicted ones leave the eligible set, and the next pass reaches further in.
    *keep_order* takes *eligible* in the caller's order instead, which disk pressure sets oldest first.
    """
    ordered = eligible if keep_order else sorted(eligible)
    sized: list[ArtifactCandidate] = []
    deferred: list[str] = []
    for artifact, checkout in ordered:
        if len(sized) >= MAX_SIZED_PER_PASS:
            deferred.append(f"{artifact}: over the {MAX_SIZED_PER_PASS}-per-pass sizing bound, not measured this pass")
            continue
        if budget_spent(deadline):
            deferred.append(f"{artifact}: the pass's time budget ran out before it was sized")
            continue
        artifact_identity, checkout_identity = path_identity(artifact), path_identity(checkout)
        if artifact_identity is None or checkout_identity is None:
            missing = "artifact" if artifact_identity is None else "checkout"
            deferred.append(f"{artifact}: {missing} identity could not be read before sizing")
            continue
        size_bytes = dir_size_bytes(artifact)
        sized.append(ArtifactCandidate(artifact, checkout, size_bytes, artifact_identity, checkout_identity))
    if not keep_order:
        sized.sort(key=lambda candidate: candidate.size_bytes, reverse=True)
    over_cap = [
        f"{candidate.artifact}: over the {MAX_EVICTIONS_PER_PASS}-per-pass cap, deferred to the next pass"
        for candidate in sized[MAX_EVICTIONS_PER_PASS:]
    ]
    return tuple(sized[:MAX_EVICTIONS_PER_PASS]), over_cap + deferred


def budget_spent(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


__all__ = [
    "MAX_EVICTIONS_PER_PASS",
    "MAX_SIZED_PER_PASS",
    "ArtifactCandidate",
    "budget_spent",
    "largest_first",
    "path_identity",
]
