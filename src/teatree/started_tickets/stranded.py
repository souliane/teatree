"""The recorded branch of a ticket's checkout, read live: the commits no remote ref reaches."""

import logging
import time
from dataclasses import dataclass, replace
from pathlib import Path

from teatree.cleanup_proof import live_remote
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import TaskAttempt, Ticket, Worktree
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY
from teatree.core.overlay_loader import get_overlay
from teatree.forge_client import forge_merged_lookup
from teatree.forge_writer.rules.push_arguments import wip_refs
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets import phases
from teatree.utils import git
from teatree.utils.git_network_budget import SPENT_MARKER
from teatree.utils.run import CommandFailedError, granted_git_network_reads, redact_secrets

logger = logging.getLogger(__name__)

DRAINABLE = (Ticket.State.CODED, Ticket.State.TESTED, *phases.IN_REVIEW)
READ_ATTEMPTS = 3
READ_PAUSE_SECONDS = 5.0
_NETWORK_READS_PER_CHECKOUT = 3


def _published(live: live_remote.LiveRemote) -> live_remote.LiveRemote:
    """*live* without the tips only a work-in-progress ref holds: such a ref keeps work, it does not publish it."""
    wip = wip_refs().removeprefix("refs/heads/")
    kept = {sha for head, sha in live.heads.items() if head.partition("/")[2].startswith(wip)}
    published = {sha for head, sha in live.heads.items() if not head.partition("/")[2].startswith(wip)}
    return replace(live, tips=live.tips - (kept - published))


def branch_and_head(branch: str, sha: str) -> str:
    return f"{branch} (head {sha[:8] or 'unreadable'})"


@dataclass(frozen=True, slots=True)
class Unpushed:
    """The tip of a checkout's recorded branch and the commits of it that no live remote ref reaches."""

    path: Path
    branch: str
    sha: str
    commits: tuple[str, ...]
    drift: str = ""


@dataclass(frozen=True, slots=True)
class Unreadable:
    """A checkout whose branch tip is known but whose remote could not be read: git's message says why."""

    path: Path
    branch: str
    sha: str
    failure: str


@dataclass(frozen=True, slots=True)
class MergedAtHead:
    """A checkout whose tip no live ref reaches heads a merge request the forge reports merged: its work landed."""

    path: Path
    branch: str
    sha: str
    request: forge_merged_lookup.MergedRequest


@dataclass(frozen=True, slots=True)
class Checkout:
    path: Path
    branch: str

    @classmethod
    def from_row(cls, row: Worktree) -> "Checkout | None":
        return cls(Path(row.worktree_path), row.branch) if row.worktree_path and row.branch else None

    @property
    def head(self) -> str:
        return local_tip(repo=str(self.path), ref=BranchRef(self.branch).qualified) if self.path.is_dir() else ""

    @property
    def named(self) -> str:
        return branch_and_head(self.branch, self.head)

    @property
    def drift(self) -> str:
        """Where the checkout stands when it is not on the ticket's branch, from local git alone: no remote is read."""
        if not self.path.is_dir():
            return ""
        head = BranchRef.resolve(repo=str(self.path), branch="HEAD").name
        if head == self.branch:
            return ""
        where = f"is on branch {head}" if head else "has a detached HEAD"
        return f"the checkout {where}, not on the ticket's branch {self.branch}"

    def reading(self, *, max_age: float | None = None) -> Unpushed | Unreadable | None:
        """``None`` when the branch is published, or the checkout itself cannot be read; *max_age* 0 reads afresh."""
        found = self.inspect(max_age=max_age)
        return None if isinstance(found, MergedAtHead) else found

    def inspect(self, *, max_age: float | None = None) -> Unpushed | Unreadable | MergedAtHead | None:
        """The reading, naming the merged merge request a tip on no live ref is the head of."""
        if not self.path.is_dir():
            return None
        sha = local_tip(repo=str(self.path), ref=BranchRef(self.branch).qualified)
        if not sha:
            logger.warning("Branch %s of %s could not be read; nothing is drained", self.branch, self.path)
            return None
        commits, failure = self._commits_on_no_live_ref(sha, max_age)
        if failure:
            return Unreadable(self.path, self.branch, sha, failure)
        if not commits:
            return None
        merged = forge_merged_lookup.merged_request(str(self.path), self.branch)
        if merged is not None and merged.get("sha") == sha:
            return MergedAtHead(self.path, self.branch, sha, merged)
        return Unpushed(self.path, self.branch, sha, tuple(commits), self.drift)

    def unpublished_reason(self) -> str:
        """Why the branch is not published, or ``""``: a remote nobody could read is never read as published."""
        match self.reading():
            case Unpushed() as found:
                return f"{len(found.commits)} commit(s) of {branch_and_head(found.branch, found.sha)} are on no remote"
            case Unreadable() as found:
                return f"the remote of {branch_and_head(found.branch, found.sha)} could not be read: {found.failure}"
        return ""

    def _commits_on_no_live_ref(self, sha: str, max_age: float | None) -> tuple[list[str], str]:
        """The commits no live ref reaches, or why the remote could not be read on every one of the bounded tries."""
        reuse_seconds = (
            float(get_overlay(FACTORY_OVERLAY).config.sweep_listing_reuse_seconds) if max_age is None else max_age
        )
        for attempt in range(1, READ_ATTEMPTS + 1):
            commits, failure = self._read_once(sha, max_age=reuse_seconds)
            if not failure:
                return commits, ""
            logger.warning("Unpushed work in %s could not be read (try %d): %s", self.path, attempt, failure)
            if SPENT_MARKER in failure:
                return [], f"{failure} (not retried: the tick's git network budget stays spent)"
            if attempt < READ_ATTEMPTS:
                time.sleep(READ_PAUSE_SECONDS)
        return [], f"{failure} (after {READ_ATTEMPTS} tries)"

    def _read_once(self, sha: str, *, max_age: float) -> tuple[list[str], str]:
        live = live_remote.read_live_remote(str(self.path), max_age=max_age)
        if live.failure:
            return [], live.failure
        try:
            commits = live_remote.commits_on_no_live_ref(str(self.path), sha, _published(live))
        except (CommandFailedError, OSError) as exc:
            return [], f"the comparison with the remote failed: {redact_secrets(' '.join(str(exc).split()))}"
        if commits and max_age > 0:
            return self._read_once(sha, max_age=0.0)
        return commits, ""


def _recorded_unpublished(ticket: Ticket) -> str:
    return str((ticket.extra or {}).get(UNPUBLISHED_CHECKOUT_KEY) or "")


def holds_unpublished_commit(ticket: Ticket) -> bool:
    """A run of the ticket ended over commits no remote had, and its next phase waits for their push."""
    return ticket.state in phases.STATE_PHASE and bool(_recorded_unpublished(ticket))


def checkouts_of(ticket: Ticket) -> list[Checkout]:
    """The checkouts the ticket's rows record that this venue can read."""
    rows = ticket.worktrees.order_by("pk")
    return [
        Checkout(Path(row.checkout_path), row.branch)
        for row in rows
        if row.claims_a_path and not row.checkout_unreadable
    ]


def unseen_work(ticket: Ticket) -> tuple[str, ...]:
    """Where work may exist that this venue cannot see: an unreadable checkout, or commits a run left on no remote."""
    unseen = [
        f"{row.checkout_path or row.repo_path}: {why}"
        for row in ticket.worktrees.order_by("pk")
        if (why := row.checkout_unreadable)
    ]
    if recorded := _recorded_unpublished(ticket):
        unseen.append(f"a run recorded work on no remote: {recorded}")
    return tuple(unseen)


def unpushed_and_dirty(checkouts: list[Checkout]) -> tuple[int, tuple[str, ...]]:
    """Commits no ref of a fresh remote listing reaches, and changed or untracked files; -1 when unreadable."""
    unpushed = 0
    dirty: list[str] = []
    with granted_git_network_reads(_NETWORK_READS_PER_CHECKOUT * len(checkouts)):
        for checkout in checkouts:
            reading = checkout.reading(max_age=0.0)
            if not checkout.head or isinstance(reading, Unreadable):
                return -1, ()
            unpushed += len(reading.commits) if reading else 0
            try:
                status = git.run_strict(
                    repo=str(checkout.path), args=["status", "--porcelain", "--untracked-files=normal"]
                )
            except (CommandFailedError, OSError):
                return -1, ()
            dirty += [f"{checkout.path}: {line[3:]}" for line in status.splitlines() if line.strip()]
    return unpushed, tuple(dirty)


def stopped_for_input(ticket_id: int) -> bool:
    """The newest coding attempt ended asking for input: the commits it left are finished, not in progress."""
    newest = (
        TaskAttempt.objects.effective()
        .filter(task__ticket_id=ticket_id, task__phase__in=phase_spellings("coding"))
        .order_by("-pk")
        .first()
    )
    return newest is not None and bool((newest.result or {}).get("needs_user_input"))


def candidates() -> dict[int, list[Checkout]]:
    """Per drainable author ticket, the checkouts its worktree rows record."""
    states = (*DRAINABLE, Ticket.State.PLAN_RECORDED)
    rows = Worktree.objects.filter(ticket__role=Ticket.Role.AUTHOR, ticket__state__in=states).select_related("ticket")
    found: dict[int, list[Checkout]] = {}
    for row in rows.order_by("pk"):
        if (checkout := Checkout.from_row(row)) is None:
            continue
        if row.ticket.state == Ticket.State.PLAN_RECORDED and not stopped_for_input(row.ticket_id):
            continue
        found.setdefault(row.ticket_id, []).append(checkout)
    return found
