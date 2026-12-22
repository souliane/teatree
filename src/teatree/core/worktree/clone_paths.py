"""Source-clone resolution shared by provisioning, cleanup, orphan-guard, reconcile.

Lives in ``teatree.core`` rather than ``teatree.core.runners`` because importing
``runners`` triggers ``runners.__init__`` which pulls in ``cleanup`` (via
``teardown``) — a circular import the moment ``cleanup`` itself wants to
resolve a clone.
"""

import logging
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from teatree import config
from teatree.config import _resolve_ep_project_path as resolve_ep_project_path
from teatree.config import clone_root
from teatree.config.discovery import overlay_entry_points
from teatree.core.intake.ticket_repos import recorded_repo_names
from teatree.core.invocation_cwd import standing_directory
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.task_checkout import task_checkout_path, task_review_repo
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.worktree import clone_provision
from teatree.core.worktree.checkout_scope import container_path_reason
from teatree.core.worktree.clone_provision import checkout_origin_project, ensure_clone_or_refuse, is_checkout_of
from teatree.core.worktree.clone_scan import find_clone_path, unambiguous_clone_path
from teatree.core.worktree.dev_repo import issue_url_slug
from teatree.core.worktree.worktree_roots import CheckoutState, probe_checkout
from teatree.project import find_project_root

if TYPE_CHECKING:
    from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity

logger = logging.getLogger(__name__)

git_common_clone_dir = clone_provision.git_common_clone_dir


def matching_clone(slug: str) -> Path | None:
    """A local checkout whose remote matches the qualified forge slug."""
    candidates = (find_project_root(), unambiguous_clone_path(clone_root(), slug))
    return next((repo for repo in candidates if repo is not None and is_checkout_of(repo, slug)), None)


def ensure_declared_clone(slug: str, ticket: Ticket | None) -> Path | None:
    """The clone of the project *slug* under the name *ticket*'s overlay declares for it; ``None`` if it declares none.

    A :class:`~teatree.core.worktree.clone_provision.CloneRefusedError` says why there is no usable clone.
    """
    if ticket is None:
        return None
    names = project_repo_identity_for_ticket(ticket).declared_names(slug)
    return ensure_clone_or_refuse(clone_root(), names[0], get_overlay_for_ticket(ticket)) if names else None


def _expected_dispatch_repos(ticket: Ticket) -> tuple[str, ...]:
    if names := recorded_repo_names(ticket):
        return names
    return (slug,) if (slug := issue_url_slug(ticket.issue_url)) else ()


def dispatch_worktree_root(ticket: Ticket, *, allow_local: bool = False) -> Path | None:
    """The first registered checkout verified against the ticket, with a legacy local cwd for execution."""
    identity: ProjectRepoIdentity | None = None
    projects: set[str] = set()
    local = None
    for worktree in ticket.worktrees.filter(part__isnull=True).order_by("pk"):
        if not worktree.claims_a_path or not (path := Path(worktree.checkout_path)).is_dir():
            continue
        if refusal := container_path_reason(path):
            logger.warning("Ticket %s skips a registered checkout: %s", ticket.pk, refusal)
            continue
        if identity is None:
            identity = project_repo_identity_for_ticket(ticket)
            projects = {identity.canonical(name).casefold() for name in _expected_dispatch_repos(ticket)}
        origin = checkout_origin_project(path)
        legacy_project = identity.canonical(worktree.repo_path).casefold()
        if origin and origin in (projects or {legacy_project}):
            return path
        if not origin and "/" not in legacy_project and legacy_project in projects:
            return path
        if allow_local and not projects and local is None and (not origin or Path(worktree.repo_path).is_absolute()):
            local = path
    return local


def dispatch_detection_root(ticket: Ticket, *, task: Task | None = None) -> Path | None:
    """Where a dispatch for *ticket* detects its stack skills: worktree, package, or clone.

    Planning is queued alongside provisioning, so a ticket with no worktree yet is the normal
    case. A ticket naming a repo with no clone here answers ``None``, never another repo's clone.
    """
    if worktree := (task_checkout_path(task) if task else dispatch_worktree_root(ticket)):
        if not (refusal := container_path_reason(Path(worktree))):
            return Path(worktree)
        logger.warning("Ticket %s detects its stack skills from its clone: %s", ticket.pk, refusal)
    if task_review_repo(task):
        return None
    if (
        isinstance(ticket.extra, dict)
        and ticket.extra.get("source") == "self_improve"
        and not recorded_repo_names(ticket)
        and not ticket.issue_url
    ):
        entry = next((entry for entry in config.discover_overlays() if entry.name == ticket.overlay), None)
        if entry is not None:
            package = entry.project_path
            if package is None:
                locator = next((ep.value for ep in overlay_entry_points() if ep.name == ticket.overlay), None)
                if locator is not None:
                    with suppress(ImportError, ValueError):
                        package = resolve_ep_project_path(locator)
            if package is not None and package.is_dir():
                return package
        logger.warning("Self-improve ticket %s has no checkout for overlay %r", ticket.pk, ticket.overlay)
        return None
    return OwnRepoCheckout(ticket).clone()


@dataclass(frozen=True, slots=True)
class OwnRepoCheckout:
    """Where the repos *ticket* itself names are checked out here, never its overlay's repos."""

    ticket: Ticket
    identity: "ProjectRepoIdentity | None" = None

    def clone(self, project: str = "") -> Path | None:
        """The first clone of a repo the ticket names whose origin is *project*, else that repo's own project."""
        names = _expected_dispatch_repos(self.ticket)
        if not names:
            if not self.ticket.overlay:
                logger.warning("Ticket %s names no repo and has no overlay", self.ticket.pk)
            return None
        workspace = clone_root()
        identity = self.identity or project_repo_identity_for_ticket(self.ticket)
        for name in names:
            slug = identity.canonical(name)
            if project and slug.casefold() != project.casefold():
                continue
            for spelling in dict.fromkeys((name, slug, *identity.declared_names(slug))):
                if candidate := find_clone_path(workspace, spelling, accepts=partial(is_checkout_of, slug=slug)):
                    return candidate
        return None

    def of_project(self, slug: str, *, allow_clone: bool = False) -> Path | None:
        """The dispatch checkout, else with *allow_clone* the clone, when it is a checkout of the project *slug*."""
        repo = dispatch_worktree_path(self.ticket)
        if not repo and allow_clone and (clone := self.clone(slug)) is not None:
            repo = str(clone)
        if not repo:
            return None
        checkout = Path(repo).absolute()
        return checkout if is_checkout_of(checkout, slug) else None


def stored_clone_path(worktree: Worktree) -> Path | None:
    """``worktree.extra['clone_path']``, but only while it still resolves as a checkout.

    The recorded path is a claim, not a fact: a deploy that relocates (or a
    hand-moved clone) leaves the row pointing at nothing, and every git probe run
    against that path answers "could not read" — which the redundancy layers then
    render as an empty unique-commit list, indistinguishable from a branch proven
    to hold nothing. Positive proof is required, so an ``INCONCLUSIVE`` probe
    falls through to a fresh scan instead of being trusted.
    """
    stored = (worktree.extra or {}).get("clone_path", "")
    if not stored:
        return None
    return Path(stored) if probe_checkout(Path(stored)) is CheckoutState.CHECKOUT else None


def clone_path_from_checkout(wt_path: str) -> Path | None:
    """The clone backing an on-disk worktree, asked of GIT rather than guessed by name.

    ``git rev-parse --git-common-dir`` answers with the MAIN clone's git directory
    (``<clone>/.git`` from a linked worktree), so its parent is the clone's working
    tree. This is the only authoritative answer available: a worktree created by a
    bare ``git worktree add`` has no recorded ``clone_path`` and its directory
    basename need not match the repo, so every name-based resolution misses it —
    and a miss is not benign. It renders as "source clone missing", which the
    redundancy layers then report as an empty unique-commit list, indistinguishable
    from a branch proven to hold nothing.

    Returns ``None`` when *wt_path* is not a git worktree or the clone it names is
    not a live checkout, so callers fall through to the name scan exactly as before.
    """
    clone = git_common_clone_dir(wt_path)
    if clone is None:
        return None
    return clone if probe_checkout(clone) is CheckoutState.CHECKOUT else None


def resolve_clone_path(workspace: Path, worktree: Worktree) -> Path | None:
    """Return the source clone path for *worktree*, with namespace fallback.

    Three tiers, most authoritative first:

    1. a :func:`stored_clone_path` that is still a live checkout;
    2. :func:`clone_path_from_checkout` — what GIT says the worktree belongs to;
    3. a :func:`find_clone_path` name scan under *workspace*.

    Tier 2 exists because tiers 1 and 3 both go by NAME, and a worktree created by a
    bare ``git worktree add`` satisfies neither: it carries no recorded ``clone_path``,
    and its directory basename is whatever the operator typed, not the repo. By name it
    would resolve to ``workspace / <basename>``, a path that does not exist. Git knows
    the answer; asking it is both cheaper and correct.

    ``None`` means no clone exists anywhere — callers read that as unverifiable and
    keep, never as "nothing here to lose".
    """
    stored = stored_clone_path(worktree)
    if stored is not None:
        return stored
    from_git = clone_path_from_checkout(worktree.worktree_path)
    if from_git is not None:
        return from_git
    return find_clone_path(workspace, worktree.repo_path)


def known_clone_paths(workspace: Path) -> set[Path]:
    """Every main clone teatree can name: each registered row's, plus the cwd when it is one.

    A row's clone is where its worktree registry and its branch config live, so
    this is the repo set any clone-wide sweep operates over. The cwd is included
    because a clone teatree has never provisioned a worktree from is invisible to
    the rows — ``.git`` being a DIRECTORY is what distinguishes it from a linked
    worktree, which carries a gitdir-pointer file instead.
    """
    clones = {
        clone.resolve()
        for worktree in Worktree.objects.all()
        if (clone := resolve_clone_path(workspace, worktree)) is not None and (clone / ".git").is_dir()
    }
    cwd = standing_directory()
    if (cwd / ".git").is_dir():
        clones.add(cwd.resolve())
    return clones


def repair_stale_clone_path(workspace: Path, worktree: Worktree) -> Path | None:
    """Rewrite a stale ``extra['clone_path']`` to the clone that exists; ``None`` when untouched.

    Only ever moves the row toward the truth: a stored path the checkout probe confirms
    is left alone, and a scan that finds nothing leaves the stale value in place as a
    breadcrumb rather than blanking the only record of where the clone was.
    """
    if stored_clone_path(worktree) is not None:
        return None
    found = find_clone_path(workspace, worktree.repo_path)
    if found is None or str(found) == (worktree.extra or {}).get("clone_path", ""):
        return None
    worktree.extra = {**(worktree.extra or {}), "clone_path": str(found)}
    worktree.save(update_fields=["extra"])
    return found
