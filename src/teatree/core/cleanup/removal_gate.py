"""The one question a removal site asks before it deletes a checkout: may this work go?

Every site (the done-worktree slice, the unattached-directory sweep, a teardown) calls
:func:`removal_decision` and deletes only on ``allowed``. The answer comes from the
work-disposition surface. Anything other than its ``safe_to_remove`` keeps the directory:
a verdict that is not a proven LANDED, a forge or task store that did not answer, a
directory that is not a git checkout, and any exception raised while asking.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from teatree.core.work_disposition.surface import assess_checkout
from teatree.core.work_disposition.verdict import Verdict

logger = logging.getLogger(__name__)

NO_CHECKOUT = "NO-CHECKOUT"
ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class RemovalDecision:
    """Whether a checkout may be removed, the verdict behind it, and the proof or the reasons."""

    allowed: bool
    verdict: str
    evidence: str

    @property
    def label(self) -> str:
        return f"{self.verdict}: {self.evidence}" if self.evidence else self.verdict


def removal_decision(checkout: str | Path) -> RemovalDecision:
    """Ask the disposition surface about *checkout*; every doubt and every error keeps it.

    A path with no directory behind it has no work to lose, so it is allowed: the caller
    still has a database row or a container to release.
    """
    path = Path(checkout)
    try:
        if not path.is_dir():
            return RemovalDecision(allowed=True, verdict=NO_CHECKOUT, evidence="no directory on disk")
        if not (path / ".git").exists():
            return RemovalDecision(
                allowed=False, verdict=Verdict.UNKNOWN.value, evidence="not a git checkout; needs investigation"
            )
        disposition = assess_checkout(str(path))
    except Exception as exc:  # a failed question is never a yes
        logger.exception("the disposition call failed for %s", path)
        return RemovalDecision(allowed=False, verdict=ERROR, evidence=f"the disposition call failed: {exc!r}")
    if disposition.safe_to_remove:
        return RemovalDecision(allowed=True, verdict=disposition.verdict.value, evidence=disposition.proof)
    reasons = "; ".join(disposition.reasons) or "no proof that the work landed"
    return RemovalDecision(allowed=False, verdict=disposition.verdict.value, evidence=reasons)


__all__ = ["ERROR", "NO_CHECKOUT", "RemovalDecision", "removal_decision"]
