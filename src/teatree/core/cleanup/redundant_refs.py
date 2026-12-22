"""Refs a remote already holds, deleted from the known clones: landed local branches and redundant resume references.

Each clone's remote-tracking refs are refreshed before any of its refs is judged, and a failed refresh leaves the
whole clone unchecked: stale tracking refs make unpushed work look pushed.
"""

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from teatree.core.cleanup.checkout_registry import candidate_clones
from teatree.core.cleanup.orphan_checkouts import orphan_has_unique_work
from teatree.core.models import Ticket, Worktree
from teatree.core.stop_snapshot import RESUME_REF_PREFIX
from teatree.core.worktree.branch_classification import effective_default_target, reset_forge_probe_cache
from teatree.core.worktree.branch_verdict import branch_landed_for_teardown
from teatree.core.worktree.venue_safe_registry import worktree_branches
from teatree.utils import git
from teatree.utils.default_branches import PROTECTED_BRANCHES
from teatree.utils.run import CommandFailedError


@dataclass(slots=True)
class RefSweep:
    removed: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return (
            f"{len(self.removed)} removed, {len(self.left)} left, {len(self.kept)} kept, "
            f"{len(self.unchecked)} unchecked"
        )

    def clones(
        self, workspace: Path, *, deadline: float, listed: Callable[[str], list[str]]
    ) -> Iterator[tuple[str, list[str]]]:
        for repo in sorted(candidate_clones(workspace)):
            if time.monotonic() >= deadline:
                self.unchecked.append(f"{repo} and later clones: pass budget exhausted")
                return
            try:
                refs = listed(repo)
            except (CommandFailedError, RuntimeError) as exc:
                self.unchecked.append(f"{repo}: its refs could not be listed ({exc})")
                continue
            if refs and not git.fetch_all_prune(repo):
                self.unchecked.append(f"{repo}: its remote refs could not be refreshed")
            elif refs:
                yield repo, refs

    def out_of_time(self, repo: str, deadline: float) -> bool:
        if time.monotonic() < deadline:
            return False
        self.unchecked.append(f"the rest of {repo}: pass budget exhausted")
        return True

    def settle(self, label: str, *, deleted: bool) -> None:
        (self.removed if deleted else self.left).append(label)


def delete_landed_branches(workspace: Path, *, deadline: float) -> RefSweep:
    """Delete each local branch the teardown's own predicate calls landed, unless a checkout or live ticket holds it."""
    reset_forge_probe_cache()
    sweep = RefSweep()
    for repo, branches in sweep.clones(workspace, deadline=deadline, listed=_unheld_branches):
        target = effective_default_target(repo)
        for branch in branches:
            if sweep.out_of_time(repo, deadline):
                return sweep
            if branch_landed_for_teardown(repo, branch, target):
                sweep.settle(f"{branch} in {repo}", deleted=git.branch_delete(repo, branch))
    return sweep


def release_redundant_resume_refs(workspace: Path, *, deadline: float) -> RefSweep:
    """Delete each resume reference whose captured work a remote already holds; keep every other one."""
    reset_forge_probe_cache()
    sweep = RefSweep()
    for repo, refs in sweep.clones(workspace, deadline=deadline, listed=_resume_refs):
        for ref in refs:
            if sweep.out_of_time(repo, deadline):
                return sweep
            if orphan_has_unique_work(repo, ref, repo):
                sweep.kept.append(f"{ref} in {repo}: it holds work no remote has")
            else:
                sweep.settle(f"{ref} in {repo}", deleted=git.check(repo=repo, args=["update-ref", "-d", ref]))
    return sweep


def _unheld_branches(repo: str) -> list[str]:
    local = git.run_strict(repo=repo, args=["for-each-ref", "--format=%(refname:short)", "refs/heads"]).split()
    live = Worktree.objects.exclude(ticket__state__in=Ticket.finished_states()).values_list("branch", flat=True)
    held = {*PROTECTED_BRANCHES, git.default_branch(repo), *worktree_branches(repo), *live}
    return sorted(set(local) - held)


def _resume_refs(repo: str) -> list[str]:
    return git.run_strict(repo=repo, args=["for-each-ref", "--format=%(refname)", RESUME_REF_PREFIX]).split()


__all__ = ["RefSweep", "delete_landed_branches", "release_redundant_resume_refs"]
