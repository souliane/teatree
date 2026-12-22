"""Register an existing linked checkout for a ticket or its follow-up pull request.

Adoption refreshes the remote-tracking ref for a published feature branch while preserving
the checked-out commit and working files. An unpublished local branch can be registered.
If a tracked branch has disappeared or the remote cannot be read, registration stops.
"""

import logging
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

from django.db import transaction

from teatree.core.intake.resolve import TicketIdentityCollisionError, _overlay_name_for_cwd, ticket_for_branch
from teatree.core.modelkit.advisory_lock import try_advisory_transaction_lock
from teatree.core.modelkit.git_observations import WorktreeProbeUnverifiableError
from teatree.core.models import Ticket, Worktree
from teatree.core.models.ticket_checkouts import preview_checkouts, ticket_worktrees
from teatree.core.work_lease import WorkIdentity, register_work_claim
from teatree.core.worktree.checkout_gitdir import (
    CheckoutKind,
    TrackedFiles,
    checkout_generation,
    classify_checkout,
    gitdir_pointer,
    runs_this_process,
)
from teatree.core.worktree.path_lookup import WorktreePathLookup, checkout_registration
from teatree.core.worktree.ticket_checkouts import named_checkouts
from teatree.core.worktree.ticket_workspace import TicketWorkspaceDivergenceError, assert_joins_ticket_workspace
from teatree.core.worktree.worktree_paths import paths_match
from teatree.instance_id import instance_id
from teatree.utils import git
from teatree.utils.default_branches import NON_FEATURE_BRANCHES
from teatree.utils.git_forge import REMOTE_READ_SECONDS, ForgeGit
from teatree.utils.git_replay import batch_read_ahead, matches_read_ahead, read_git_batch
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.git_status import tracked_paths
from teatree.utils.git_sync import RemoteReadError, fetch_branch, remote_heads
from teatree.utils.git_upstream import branch_upstream
from teatree.utils.git_worktree_query import repo_name_for_checkout
from teatree.utils.run import CommandFailedError, TimeoutExpired
from teatree.utils.url_slug import slug_from_issue_or_pr_url

logger = logging.getLogger(__name__)


class WorktreeAdoptError(RuntimeError):
    """Raised when an on-disk worktree cannot be adopted onto a ticket.

    Each guardrail failure (not a git worktree, not on a feature branch, a row
    already claiming this ``(ticket, repo, branch)`` or this path) raises with a
    message ``pr create`` surfaces verbatim, so the caller learns why adoption
    was refused instead of hitting a raw ORM error.
    """


class NotAWorktreeError(WorktreeAdoptError):
    """The adopted path is not a linked git worktree.

    Its own type so the CLI boundary can tell "the operator stood outside a
    worktree" from "the operator's directory never crossed the container
    boundary" — the same refusal here, opposite fixes there — without
    duplicating this module's ``.git``-is-a-file predicate.
    """


class UnreachableGitdirError(WorktreeAdoptError):
    """The checkout is a linked worktree whose gitdir this venue cannot see.

    Its own type because the fix is the opposite of every sibling refusal's: the
    directory IS the right one and the operator IS standing in it — what is missing
    is the clone the pointer names (a host ``git worktree add`` tree whose clone the
    container never mounts). Without it the branch read below returns nothing and the
    refusal blamed the branch, sending the operator to audit a branch that is fine.
    """


def assert_adoptable(cwd_path: Path) -> None:
    """Refuse *cwd_path* unless it is a linked worktree this venue can query.

    The single classification every adoption path shares, so ``pr create`` and the
    ``worktree adopt`` verb refuse the same shapes with the same cause named.
    """
    kind = classify_checkout(cwd_path)
    if kind is CheckoutKind.LINKED_WORKTREE:
        return
    if kind is CheckoutKind.UNREACHABLE_GITDIR:
        msg = (
            f"Refusing to adopt {cwd_path}: its gitdir {gitdir_pointer(cwd_path)} does not exist "
            "here, so no git command can answer for this checkout. The clone it was cut from is "
            "not visible in this venue — mount it at the same path, or re-cut the worktree from a "
            "clone that is."
        )
        raise UnreachableGitdirError(msg)
    if kind is CheckoutKind.MAIN_CLONE:
        what = "the tree the factory runs from" if runs_this_process(cwd_path) else "a main clone"
        msg = f"Refusing to adopt {cwd_path}: not a git worktree — this is {what} (its .git is a directory)."
        raise NotAWorktreeError(msg)
    msg = (
        f"Refusing to adopt {cwd_path}: not a git worktree (its .git is not a file). "
        "Stand inside the worktree directory you want to adopt."
    )
    raise NotAWorktreeError(msg)


def assert_ticket_checkout(cwd_path: Path, branch: str, *, forge: ForgeGit | None = None) -> None:
    """Validate a feature checkout and fetch its published branch before any registration."""
    assert_adoptable(cwd_path)
    if not branch or branch in NON_FEATURE_BRANCHES:
        msg = f"Refusing to adopt {cwd_path}: not on a feature branch (branch={branch or '<none>'!r})."
        raise WorktreeAdoptError(msg)

    repo = str(cwd_path)
    upstream = branch_upstream(repo, branch)
    remotes = git.run(repo=repo, args=["remote"]).splitlines()
    remote = upstream.effective_remote
    if not upstream.remote or upstream.remote == ".":
        if not remotes:
            return
        if remote not in remotes:
            if len(remotes) != 1:
                msg = f"Cannot determine which remote holds {branch!r}. Configure its upstream before adoption."
                raise WorktreeAdoptError(msg)
            remote = remotes[0]
    try:
        if not _refresh_branch(repo, branch, remote, forge=forge) and (
            upstream.own_remote_ref_exists
            or (upstream.remote == remote and upstream.merge_ref == upstream.own_merge_ref)
        ):
            msg = f"Cannot adopt {branch!r}: its published branch is missing from {remote!r}."
            raise WorktreeAdoptError(msg)
    except RemoteReadError as exc:
        msg = f"Cannot refresh {branch!r} from {remote!r} before adoption: {exc}"
        raise WorktreeAdoptError(msg) from exc


def _refresh_branch(repo: str, branch: str, remote: str, *, forge: ForgeGit | None) -> bool:
    if forge is None:
        if branch not in remote_heads(repo, [branch], remote=remote):
            return False
        fetch_branch(repo, branch, remote=remote)
        return True
    tip = forge.branch_tip(branch)
    if tip.listing_failed:
        msg = "the approved repository could not be read"
        raise RemoteReadError(msg)
    if not tip.sha:
        return False
    fetched = forge.fetch_here(
        f"refs/heads/{branch}",
        f"refs/remotes/{remote}/{branch}",
        env=git_env_non_interactive(),
        timeout=REMOTE_READ_SECONDS,
    )
    if fetched.returncode:
        msg = "the branch could not be fetched from the approved repository"
        raise RemoteReadError(msg)
    return True


def path_owner_for(cwd_path: Path, *, pending: tuple[Worktree, ...] = ()) -> Worktree | None:
    """The ``Worktree`` row (if any) that already records *cwd_path*.

    Shared by the CLI's early refusal (before any ticket is resolved) and
    :func:`adopt_worktree_for_ticket`'s own guard, so "no row already claims
    this path" is implemented once.
    """
    for row in pending:
        if paths_match(Path(row.worktree_path), cwd_path):
            return row
    return WorktreePathLookup().match(str(cwd_path), ancestors=False)


def _checked_checkout(cwd: str, *, repo_name: str = "", forge: ForgeGit | None = None) -> tuple[Path, str, str]:
    """The path, branch and repository of the checkout at *cwd*, once every git check adoption makes has passed."""
    cwd_path = Path(cwd).resolve()
    assert_adoptable(cwd_path)
    if not matches_read_ahead(("adoption-source", (cwd,), ""), (cwd_path, checkout_generation(cwd_path, None))):
        msg = f"The checkout at {cwd_path} changed since it was identified."
        raise WorktreeAdoptError(msg)
    branch = git.current_branch(repo=str(cwd_path))
    assert_ticket_checkout(cwd_path, branch, forge=forge)
    return cwd_path, branch, repo_name or repo_name_for_checkout(cwd_path)


def read_adoption_git(cwd: str) -> tuple[Path, str, str] | None:
    """Read the git :func:`adopt_worktree_for_ticket` reads for *cwd*, so the write window it adopts in replays it."""
    with suppress(WorktreeAdoptError, CommandFailedError, OSError):
        return _checked_checkout(cwd)
    return None


def adopt_worktree_for_ticket(
    ticket: Ticket, *, cwd: str, repo_name: str = "", forge: ForgeGit | None = None
) -> Worktree:
    """Register a feature checkout in the ticket's workspace and claim its branch.

    The checkout path and the ticket's repository/branch pair must both be unclaimed.
    The shipping gate checks that the adopted branch has commits ahead of its base.
    """
    expected = checkout_generation(Path(cwd).resolve(), None)
    checked = _checked_checkout(cwd, repo_name=repo_name, forge=forge)
    return _register(_available_worktree(ticket, *checked), expected=expected)


def _available_worktree(ticket: Ticket, cwd_path: Path, branch: str, repo_name: str) -> Worktree:
    _check_registration(ticket, cwd_path, branch, repo_name)
    return Worktree(
        ticket=ticket,
        overlay=ticket.overlay,
        repo_path=repo_name,
        branch=branch,
        extra={"worktree_path": str(cwd_path)},
    )


def _check_registration(ticket: Ticket, cwd_path: Path, branch: str, repo_name: str) -> None:
    try:
        assert_joins_ticket_workspace(ticket, cwd_path)
    except TicketWorkspaceDivergenceError as exc:
        raise WorktreeAdoptError(str(exc)) from exc

    rows = ticket_worktrees(ticket)
    if any((row.repo_path, row.branch) == (repo_name, branch) for row in rows):
        msg = (
            f"Ticket {ticket.pk} already has a worktree row for repo {repo_name!r} on branch "
            f"{branch!r}; refusing to adopt a duplicate."
        )
        raise WorktreeAdoptError(msg)

    path_owner = path_owner_for(cwd_path, pending=tuple(row for row in rows if row.pk is None))
    if path_owner is not None:
        msg = (
            f"Worktree #{path_owner.pk} (ticket {path_owner.ticket.pk}) already records {cwd_path}; "
            "refusing to adopt a path another row owns."
        )
        raise WorktreeAdoptError(msg)


def _register(worktree: Worktree, *, expected: tuple[object, ...] | None = None) -> Worktree:
    path, ticket = Path(worktree.checkout_path), worktree.ticket
    identity = WorkIdentity(repo=worktree.repo_path, branch=worktree.branch, issue_url=ticket.issue_url)
    with checkout_registration(ticket, path, worktree.branch, conflict=WorktreeAdoptError, expected=expected):
        if not all(try_advisory_transaction_lock(slot) for slot in identity.slots()):
            msg = f"Another ticket is registering {worktree.branch} of {worktree.repo_path}."
            raise WorktreeAdoptError(msg)
        _check_registration(ticket, path, worktree.branch, worktree.repo_path)
        worktree.save(force_insert=True)
        register_work_claim(identity, owner=instance_id())
        return worktree


class _CheckoutContents(NamedTuple):
    path: Path
    branch: str | None
    gitdir: Path | None

    def verify_generation(self, ticket: Ticket, files: TrackedFiles | None = None) -> None:
        address = (str(ticket.pk), str(self.path))
        generation = checkout_generation(self.path, self.branch, registered=self.branch is None)
        if (
            not generation
            or (files is not None and not files.unchanged())
            or self.gitdir != generation[0]
            or not matches_read_ahead(("checkout-generation", address, ""), generation)
        ):
            msg = f"Ticket {ticket.pk}: checkout changed before registration at {self.path}"
            raise WorktreeProbeUnverifiableError(msg)

    def tracked_files(self, ticket: Ticket) -> TrackedFiles:
        address = (str(ticket.pk), str(self.path))
        try:
            return read_git_batch("checkout-tracked", address, lambda: TrackedFiles(tracked_paths(str(self.path))))
        except (CommandFailedError, TimeoutExpired, OSError, UnicodeError) as exc:
            msg = f"Ticket {ticket.pk}: could not read tracked files of checkout {self.path}"
            raise WorktreeProbeUnverifiableError(msg) from exc


class _NamedCheckout(NamedTuple):
    path: Path
    branch: str
    repo: str
    overlay: str
    gitdir: Path | None

    def verify(self, address: tuple[str, ...]) -> None:
        checked = read_git_batch("named-adoption", address, partial(read_adoption_git, str(self.path)))
        if checked != (self.path, self.branch, self.repo) or not matches_read_ahead(
            ("checkout-verified", address, ""), checked
        ):
            msg = f"Cannot verify checkout at {self.path} against adoption preflight"
            raise WorktreeProbeUnverifiableError(msg)

    def available(self, ticket: Ticket) -> Worktree | None:
        if (
            not _is_one_of_its_repos(ticket, self.repo)
            or ticket_for_branch(self.branch, overlay=self.overlay) != ticket
        ):
            return None
        return _available_worktree(ticket, self.path, self.branch, self.repo)


def _named_paths(ticket: Ticket) -> list[Path]:
    try:
        return named_checkouts(ticket)
    except OSError:
        logger.warning("Ticket %s: the workspace roots could not be read for a hand-cut checkout", ticket.pk)
        return []


def _named_checkouts(ticket: Ticket, candidates: list[Path]) -> list[_NamedCheckout]:
    found: dict[Path, _NamedCheckout] = {}
    for candidate in candidates:
        try:
            path = candidate.resolve()
            if path not in found and (overlay := _overlay_name_for_cwd(path)):
                pointer = gitdir_pointer(path)
                found[path] = _NamedCheckout(
                    path,
                    git.current_branch(repo=str(path)),
                    repo_name_for_checkout(path),
                    overlay,
                    pointer,
                )
        except (CommandFailedError, OSError) as refused:
            logger.info("Ticket %s: checkout %s not identified: %s", ticket.pk, candidate, refused)
    return list(found.values())


def _checkout_snapshot(ticket: Ticket) -> tuple[tuple[object, ...], list[_NamedCheckout]]:
    key = (str(ticket.pk),)
    recorded = tuple(
        (
            row.pk,
            row.repo_path,
            row.branch,
            row.checkout_path,
            checkout_generation(Path(row.checkout_path), None, registered=True)[:5],
        )
        for row in ticket_worktrees(ticket, include_parts=False)
    )
    identity = (ticket.issue_url, ticket.overlay, tuple(ticket.repos or ()), recorded)
    if not matches_read_ahead(("checkout-ownership", key, ""), identity):
        msg = f"Ticket {ticket.pk}: checkout ownership changed before completion"
        raise WorktreeProbeUnverifiableError(msg)
    if not ticket.issue_number or recorded:
        return identity, []
    paths = _named_paths(ticket)
    inventory = frozenset((path, checkout_generation(path, None, registered=True)[:5]) for path in paths)
    if not matches_read_ahead(("checkout-inventory", key, ""), inventory):
        msg = f"Ticket {ticket.pk}: checkout identity changed before completion"
        raise WorktreeProbeUnverifiableError(msg)
    candidates = read_git_batch("named-checkouts", key, partial(_named_checkouts, ticket, paths))
    if not matches_read_ahead(("checkout-candidates", key, ""), frozenset(candidates)):
        msg = f"Ticket {ticket.pk}: checkout identity changed before completion"
        raise WorktreeProbeUnverifiableError(msg)
    return identity, candidates


def checkout_exit_identity(ticket: Ticket) -> tuple[object, ...]:
    owners = WorktreePathLookup()
    recorded, candidates = _checkout_snapshot(ticket)
    return recorded, frozenset((item, owners.match(str(item.path), ancestors=False)) for item in candidates)


def _registered_contents(ticket: Ticket, *, preview: bool) -> dict[_CheckoutContents, TrackedFiles]:
    verified: dict[_CheckoutContents, TrackedFiles] = {}
    for worktree in ticket_worktrees(ticket, include_parts=False):
        path = Path(worktree.checkout_path)
        if not worktree.claims_a_path:
            continue
        if not preview and not batch_read_ahead("checkout-tracked", (str(ticket.pk), str(path))):
            continue
        gitdir = gitdir_pointer(path) or (path / ".git").resolve()
        if gitdir.is_dir():
            contents = _CheckoutContents(path, None, gitdir)
            contents.verify_generation(ticket)
            verified[contents] = contents.tracked_files(ticket)
    return verified


def adopt_named_checkouts(ticket: Ticket, *, preview: bool = False) -> list[Worktree]:
    """Reuse the Git snapshot, but decide ownership again in the completion transaction."""
    key = (str(ticket.pk),)
    _, candidates = _checkout_snapshot(ticket)
    adopted: list[Worktree] = []
    verified = _registered_contents(ticket, preview=preview)
    for candidate in candidates:
        with preview_checkouts(ticket, adopted):
            try:
                row = candidate.available(ticket)
            except (WorktreeAdoptError, TicketIdentityCollisionError, OSError) as refused:
                logger.info("Ticket %s: checkout %s not registered: %s", ticket.pk, candidate.path, refused)
                row = None
        address = (*key, str(candidate.path))
        if not matches_read_ahead(("checkout-eligible", address, ""), row is not None):
            msg = f"Ticket {ticket.pk}: checkout ownership changed while preparing {candidate.path}"
            raise WorktreeProbeUnverifiableError(msg)
        if row is not None:
            candidate.verify(address)
            contents = _CheckoutContents(candidate.path, candidate.branch, candidate.gitdir)
            contents.verify_generation(ticket)
            adopted.append(row)
            verified[contents] = contents.tracked_files(ticket)
    if preview:
        return adopted
    try:
        with transaction.atomic():
            for row in adopted:
                _register(row)
            for contents, files in verified.items():
                contents.verify_generation(ticket, files)
            return adopted
    except WorktreeAdoptError as exc:
        msg = f"Ticket {ticket.pk}: checkout ownership changed before registration"
        raise WorktreeProbeUnverifiableError(msg) from exc


def _is_one_of_its_repos(ticket: Ticket, repo: str) -> bool:
    """A recorded repo set decides; without one, only the issue's own repo can be the ticket's checkout."""
    if ticket.repos:
        return repo in ticket.repos
    return repo == slug_from_issue_or_pr_url(urlparse(ticket.issue_url).path).rsplit("/", 1)[-1]
