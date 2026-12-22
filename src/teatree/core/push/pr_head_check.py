"""Report what a push leaves on the branch's open PR.

A push can land on the remote ref while the PR keeps showing an older head. No GitLab read
of the PR head exists here, so ``confirm_pr_head`` never claims the PR carries the pushed sha:
it says whether an open PR exists and when the question could not be answered.
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from teatree.core.forge_pr_probe import PrProbe, PrProbeOutcome, find_open_pr_for_branch, forge_for_repo


class PrHeadStatus(StrEnum):
    NO_OPEN_PR = "no-open-pr"
    NOT_CHECKED = "not-checked"
    UNVERIFIABLE = "unverifiable"


_PASSING = frozenset({PrHeadStatus.NO_OPEN_PR, PrHeadStatus.NOT_CHECKED})


@dataclass(frozen=True, slots=True)
class PrHeadVerdict:
    status: PrHeadStatus
    detail: str

    @property
    def ok(self) -> bool:
        return self.status in _PASSING

    def as_dict(self) -> dict[str, str]:
        return {"status": self.status.value, "detail": self.detail}


def confirm_pr_head(repo: str | Path, branch: str, pushed_sha: str) -> PrHeadVerdict:
    """Return whether the open PR for *branch* exists; an unreadable origin remote is never a pass."""
    forge = forge_for_repo(repo)
    if forge is None:
        return PrHeadVerdict(
            PrHeadStatus.UNVERIFIABLE,
            f"could not read the origin remote of {repo}; the push delivered {pushed_sha} and the PR is unconfirmed",
        )
    return _uncompared(find_open_pr_for_branch(repo, branch), branch, pushed_sha, forge)


def _uncompared(probe: PrProbe, branch: str, pushed_sha: str, forge: str) -> PrHeadVerdict:
    if probe.outcome is PrProbeOutcome.NONE:
        return PrHeadVerdict(PrHeadStatus.NO_OPEN_PR, f"no open PR for '{branch}'; nothing to compare")
    if probe.is_found:
        return PrHeadVerdict(PrHeadStatus.NOT_CHECKED, f"{probe.url} is open; the PR head was not compared")
    return PrHeadVerdict(
        PrHeadStatus.NOT_CHECKED,
        f"could not tell whether '{branch}' has an open PR on {forge}; "
        f"the push delivered {pushed_sha} and no PR head was compared",
    )
