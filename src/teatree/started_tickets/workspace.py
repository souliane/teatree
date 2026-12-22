"""The checkouts under an overlay's workspaces root, read with read-only git and never changed."""

from dataclasses import dataclass
from pathlib import Path

from teatree.config import worktree_root
from teatree.config.branch_namespace import branch_prefix
from teatree.core.intake.ticket_repos import Claim, checkout_claim
from teatree.core.models import Ticket, Worktree
from teatree.core.models.shippable_work import worktree_holds_shippable_work
from teatree.core.worktree.checkout_gitdir import CheckoutKind, classify_checkout
from teatree.started_tickets.issue_ref import IssueRef
from teatree.utils import git
from teatree.utils.git_worktree_query import repo_name_for_checkout

_SCANNED_KINDS = frozenset({CheckoutKind.LINKED_WORKTREE, CheckoutKind.UNREACHABLE_GITDIR})


@dataclass(frozen=True, slots=True)
class Checkout:
    path: Path
    branch: str
    slug: str
    gitdir_reachable: bool = True

    @classmethod
    def at(cls, path: Path, kind: CheckoutKind) -> "Checkout":
        if kind is CheckoutKind.UNREACHABLE_GITDIR:
            return cls(path, "", "", gitdir_reachable=False)
        return cls(path, git.current_branch(repo=str(path)), git.remote_slug(repo=str(path)))

    @property
    def readable(self) -> bool:
        return self.gitdir_reachable and bool(self.branch and self.slug)

    @property
    def unreadable_because(self) -> str:
        return "could not be read" if self.gitdir_reachable else "has a gitdir this venue cannot reach"

    def may_belong_to(self, ref: IssueRef, recorded_branch: str) -> bool:
        """Over-matching only holds a ticket, so the ticket dir, the branch and the recorded branch each count."""
        prefix = f"{ref.number}-"
        return (
            self.path.parent.name.startswith(prefix)
            or self.branch.startswith(prefix)
            or (bool(recorded_branch) and self.branch == recorded_branch)
        )

    def claim_of(self, ticket: Ticket) -> Claim:
        return checkout_claim(ticket, repo=self.slug, branch=self.branch)

    def holds_shippable_work(self, ticket: Ticket) -> bool:
        probe = Worktree(
            ticket=ticket,
            overlay=ticket.overlay,
            repo_path=repo_name_for_checkout(self.path),
            branch=self.branch,
            extra={"worktree_path": str(self.path)},
        )
        return worktree_holds_shippable_work(probe)


@dataclass(frozen=True, slots=True)
class Workspace:
    checkouts: tuple[Checkout, ...]

    @classmethod
    def scan(cls, overlay: str, ticket_number: str = "") -> "Workspace":
        root = worktree_root(overlay=overlay)
        ticket_dirs = f"{ticket_number}-*" if ticket_number else "*"
        paths = sorted({*root.glob(f"{ticket_dirs}/*"), *root.glob(f"{branch_prefix()}{ticket_dirs}/*")})
        kinds = ((path, classify_checkout(path)) for path in paths)
        return cls(tuple(Checkout.at(path, kind) for path, kind in kinds if kind in _SCANNED_KINDS))

    def candidates(self, ticket: Ticket, ref: IssueRef) -> list[Checkout]:
        """Checkouts that may hold the ticket's work: one a same-numbered ticket alone claims is not one."""
        recorded = str((ticket.extra or {}).get("branch", ""))
        return [
            checkout
            for checkout in self.checkouts
            if checkout.may_belong_to(ref, recorded)
            and (not checkout.readable or checkout.claim_of(ticket) is not Claim.RIVAL)
        ]
