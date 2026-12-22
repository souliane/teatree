"""Checkout evidence for a ticket taken from a merge request."""

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from teatree.core.intake.mr_source import MergeRequestSource
from teatree.core.intake.repo_scope import RepoIdentity
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models import Ticket
from teatree.core.models.ticket_status import taken_as_ours_at
from teatree.core.worktree.branch_currency import tracking_head
from teatree.core.worktree.clone_provision import CloneRefusedError, clone_at_destination
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.utils import git
from teatree.utils.git_sync import fetch_branch
from teatree.utils.url_slug import pr_ref_from_url


@dataclass(frozen=True, slots=True)
class SourceCheckout(MergeRequestSource):
    url: str

    @classmethod
    def for_ticket(cls, ticket: Ticket) -> "SourceCheckout | None":
        raw = (ticket.extra or {}).get("mr_source")
        if raw is None and (not pr_ref_from_url(ticket.issue_url) or not taken_as_ours_at(ticket)):
            return None
        raw = raw if isinstance(raw, dict) else {}
        source = MergeRequestSource(repo=raw.get("repo", ""), branch=raw.get("branch", ""), head=raw.get("head", ""))
        parsed = urlsplit(ticket.issue_url)
        return cls(source.repo, source.branch, source.head, f"{parsed.scheme}://{parsed.netloc}/{source.repo}.git")

    def named_repository(self, ticket: Ticket) -> str:
        identity = project_repo_identity_for_ticket(ticket)
        return next(
            (repo for repo in ticket.repos or () if identity.canonical(repo).casefold() == self.repo.casefold()), ""
        )

    def permits(self, branch: str, path: str) -> bool:
        return not self.refusal and branch == self.branch and (not path or self.matches_checkout(path))

    def matches_origin(self, checkout: str | Path) -> bool:
        expected = RepoIdentity.from_remote(self.url)
        return bool(expected.host and expected == RepoIdentity.from_remote(git.remote_url(str(checkout))))

    def matches_checkout(self, path: str) -> bool:
        return (
            self.matches_origin(path)
            and git.current_branch(path) == self.branch
            and self.head == git.run(repo=path, args=["rev-parse", "--verify", "HEAD"])
        )

    def clone_at_head(self, root: Path) -> Path | None:
        try:
            clone = find_clone_path(root, self.repo, accepts=self.matches_origin)
            clone = clone or clone_at_destination(root, self.repo, self.url)
            if not self.matches_origin(clone):
                return None
            fetch_branch(str(clone), self.branch)
        except (CloneRefusedError, git.RemoteReadError):
            return None
        return clone if tracking_head(str(clone), self.branch) == self.head else None
