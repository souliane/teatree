"""Shared dual-forge PR payload extractors.

One canonical head-SHA reader for both forge shapes, imported by every scanner that
emits a PR signal — ``reviewer_prs`` (its review-cache keys) and ``my_prs`` (the
``my_pr.failed`` payload that feeds the ``RedMrFixAttempt`` ledger). A scanner that
re-derives the head SHA locally would diverge, silently, on the next forge-shape change.
"""

from typing import cast

from teatree.core.intake.forge_payload import head_sha
from teatree.types import RawAPIDict


def base_sha(pr: RawAPIDict) -> str:
    """The PR's base commit SHA across forge shapes, or ``""`` when the hit carries none.

    The enriched GitHub hit carries it top-level as ``base_sha``; a GitHub REST PR nests it under
    ``base.sha`` and a GitLab MR detail under ``diff_refs.base_sha``.
    """
    sha = pr.get("base_sha")
    if isinstance(sha, str):
        return sha
    for key, field in (("base", "sha"), ("diff_refs", "base_sha")):
        nested = pr.get(key)
        if isinstance(nested, dict) and isinstance(found := cast("RawAPIDict", nested).get(field), str):
            return found
    return ""


__all__ = ["base_sha", "head_sha"]
