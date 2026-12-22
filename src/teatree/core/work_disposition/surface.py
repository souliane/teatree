"""The front door every caller uses: ``assess`` one branch, ``assess_branches`` many, ``assess_checkout`` a path.

Read-only. A caller that removes, prunes or sweeps reads ``safe_to_remove`` and keeps
its own guarded removal code; nothing here touches a ref, a checkout or the forge.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from teatree.core.work_disposition.evidence import EvidenceCollector, ForgeProbe, LiveProbe, WorkEvidence
from teatree.core.work_disposition.facts import forge_facts, live_facts
from teatree.core.work_disposition.verdict import WorkDisposition, decide
from teatree.core.worktree.branch_classification import effective_default_target
from teatree.utils import git
from teatree.utils.git_run import run_with_status
from teatree.utils.run import CommandFailedError

#: ``git symbolic-ref --quiet`` exits 1 when HEAD is detached and higher on a real failure.
_DETACHED = 1


@dataclass(frozen=True, slots=True)
class Witnesses:
    """Which non-git witnesses to ask: both by default; a caller with no forge or no task store turns one off."""

    forge: bool = True
    task_store: bool = True

    def forge_probe(self) -> ForgeProbe | None:
        return forge_facts if self.forge else None

    def live_probe(self) -> LiveProbe | None:
        return live_facts if self.task_store else None


def assess(repo: str, branch: str, *, target: str = "", witnesses: Witnesses | None = None) -> WorkDisposition:
    """The disposition of *branch* in *repo* against *target* (the repo's real default branch when empty)."""
    return assess_branches(repo, [branch], target=target, witnesses=witnesses)[0]


def assess_branches(
    repo: str, branches: Iterable[str], *, target: str = "", witnesses: Witnesses | None = None
) -> list[WorkDisposition]:
    asked = witnesses or Witnesses()
    collector = EvidenceCollector(repo, target or effective_default_target(repo))
    return [
        decide(collector.collect(branch, forge=asked.forge_probe(), live=asked.live_probe())) for branch in branches
    ]


def _checked_out(repo: str) -> str:
    """The branch *repo* has checked out, or its commit when HEAD is detached; any other git failure raises."""
    named = run_with_status(repo=repo, args=["symbolic-ref", "--quiet", "--short", "HEAD"])
    if named.returncode == 0:
        return named.stdout.strip()
    if named.returncode != _DETACHED:
        raise CommandFailedError(named.args, named.returncode, named.stdout, named.stderr)
    return git.run_strict(repo=repo, args=["rev-parse", "--verify", "--quiet", "HEAD"])


def assess_checkout(path: str, *, target: str = "", witnesses: Witnesses | None = None) -> WorkDisposition:
    """The disposition of whatever *path* has checked out; a HEAD git cannot read is UNKNOWN, never removable."""
    resolved = str(Path(path).resolve())
    try:
        head = _checked_out(resolved)
    except CommandFailedError as exc:
        unread = WorkEvidence(repo=resolved, branch="HEAD", target=target, error=f"git could not read HEAD: {exc}")
        return decide(unread)
    return assess(resolved, head, target=target, witnesses=witnesses)


def local_branches(repo: str) -> list[str]:
    listing = git.run(repo=repo, args=["for-each-ref", "--format=%(refname:short)", "refs/heads"])
    return [name for name in listing.splitlines() if name]


__all__ = ["Witnesses", "assess", "assess_branches", "assess_checkout", "local_branches"]
