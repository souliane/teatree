"""Check out the repositories a ticket names, on its branch: the one step a plan and an in-flight expansion share."""

from dataclasses import dataclass
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from teatree.config import clone_root
from teatree.core.intake.smoke_repository import smoke_repository
from teatree.core.intake.ticket_branch import first_branch
from teatree.core.intake.ticket_repos import recorded_repo_names
from teatree.core.models import Ticket
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.runners import WorktreeProvisioner
from teatree.core.runners.base import RunnerResult
from teatree.core.worktree.branch_currency import fetch_target_head
from teatree.core.worktree.clone_paths import OwnRepoCheckout
from teatree.core.worktree.clone_provision import ensure_clone
from teatree.utils.git_default_branch import origin_default_branch_or_local_main
from teatree.utils.git_run import replace_free_runner
from teatree.utils.run import TimeoutExpired


def check_out_named_repos(ticket: Ticket) -> RunnerResult:
    """Check out each repository the ticket names that has no checkout, on its branch (derived when it has none)."""
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    if not extra.get("branch"):
        description = str(extra.get("description") or extra.get("issue_title") or "")
        ticket.merge_extra(set_keys={"branch": first_branch(ticket, description)})
    try:
        return WorktreeProvisioner(ticket).run()
    except (ImproperlyConfigured, OSError, RuntimeError, ValueError, TimeoutExpired) as exc:
        return RunnerResult(ok=False, detail=f"{type(exc).__name__}: {exc}")


def planning_clones(ticket: Ticket) -> dict[str, Path]:
    """The main clone a plan reads for each repository the ticket may change, cloned where this box has none yet.

    The repositories are the ones the ticket records, else every one its overlay declares. One that cannot be cloned
    is left out and its refusal logged.
    """
    try:
        overlay = get_overlay_for_ticket(ticket)
    except ImproperlyConfigured:
        return {}
    names = recorded_repo_names(ticket) or overlay.get_workspace_repos()
    clones = {name: ensure_clone(clone_root(), name, overlay) for name in names}
    return {name: clone for name, clone in clones.items() if clone is not None}


def planning_target_head(ticket: Ticket) -> str:
    repo = dispatch_worktree_path(ticket)
    return fetch_target_head(repo, origin_default_branch_or_local_main(repo)) if repo else ""


class TargetHistoryUnreadableError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class SmokePlanningTarget:
    checkout: str
    head: str

    def contains(self, sha: str) -> bool:
        git_in = replace_free_runner(self.checkout)
        code, read = git_in("rev-parse", "--quiet", "--verify", f"{sha}^{{commit}}")
        is_commit = code == 0 and read.strip() == sha
        if is_commit:
            code, _ = git_in("merge-base", "--is-ancestor", sha, self.head)
        if code not in {0, 1}:
            msg = f"git exited {code} reading the target history of {self.checkout}"
            raise TargetHistoryUnreadableError(msg)
        return is_commit and code == 0


def smoke_planning_target(ticket: Ticket, *, allow_clone: bool = False) -> SmokePlanningTarget | None:
    verified = smoke_repository(ticket)
    if verified is None:
        return None
    factory, identity = verified
    checkout = OwnRepoCheckout(ticket, identity).of_project(factory.canonical_path, allow_clone=allow_clone)
    if checkout is None:
        return None
    head = fetch_target_head(str(checkout), f"origin/{factory.default_branch}")
    return SmokePlanningTarget(str(checkout), head) if head else None
