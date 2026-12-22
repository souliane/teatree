"""Materialise a missing source clone so provisioning needs no pre-seeded workspace.

``find_clone_path`` answers "is there a clone here?"; this module answers "make
sure there is one". The distinction is what lets a runtime own its workspace
instead of inheriting one.

The containerized stack is the case that forces it. Its clone root is a
container-owned volume, not a bind of the operator's ``~/workspace``: a git
worktree records an ABSOLUTE ``gitdir`` pointer into its source clone, so sharing
a clone across the boundary works only where the two venues agree on its path,
and a bind that lands the operator's clones at a DIFFERENT container path makes
every worktree structurally unusable on the other side (``fatal: not a git
repository``, naming a gitdir the reading venue has no such path for). So the
container clones what it needs into its own root. What the root then holds for
a repo may be a link to a clone mounted at
PATH IDENTITY — the deploy checkout, which every venue names the same way
— and that is the shape a shared clone has to take.

Cloning is by definition a network operation against a private remote, so it
depends on the runtime's git credential helper being wired (the container entrypoint
registers ``glab`` for its host). A failure is reported, never retried
blind and never fatal to the caller — provisioning degrades to the same
"no clone found" it had before.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config.loader import clone_root
from teatree.core.worktree.checkout_scope import path_under_root
from teatree.core.worktree.clone_scan import clone_candidates, find_clone_path
from teatree.paths import data_dir_root
from teatree.utils import git
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.git_forge import repository_of
from teatree.utils.git_read_lane import GitHubReadLane
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.run import SUBPROCESS_UNREACHABLE, CommandFailedError, TimeoutExpired, run_allowed_to_fail

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)

#: A cold clone of a large monorepo over a slow link is minutes, not seconds. Long
#: enough that a healthy clone is never cut off; bounded so a hung transport cannot
#: wedge provisioning forever.
CLONE_TIMEOUT_SECONDS = 1800
_DETAIL_CHARS = 300


class CloneFailure(StrEnum):
    NO_CREDENTIAL = "no credential reached git"
    AUTH = "authentication was refused"
    NETWORK = "the remote could not be reached"
    NOT_FOUND = "the remote has no such repository"
    DISK = "the clone root is full or not writable"
    TIMEOUT = "the clone ran past its time limit"
    BLOCKED = "the destination exists and is not a git checkout"
    TAKEN = "the destination holds another project's clone"
    OUTSIDE_ROOT = "the repository name leaves the clone root"
    OTHER = "git could not clone"


_STDERR_MARKERS: tuple[tuple[CloneFailure, tuple[str, ...]], ...] = (
    (CloneFailure.NO_CREDENTIAL, ("could not read username", "could not read password", "terminal prompts disabled")),
    (
        CloneFailure.AUTH,
        (
            "authentication failed",
            "permission denied",
            "access denied",
            "returned error: 401",
            "returned error: 403",
        ),
    ),
    (CloneFailure.DISK, ("no space left", "disk quota", "read-only file system")),
    (CloneFailure.NOT_FOUND, ("not found", "does not appear to be a git repository", "returned error: 404")),
    (
        CloneFailure.NETWORK,
        ("could not resolve host", "timed out", "connection refused", "network is unreachable", "unable to access"),
    ),
)


class CloneRefusedError(RuntimeError):
    """A clone or fetch that did not happen, with the cause a caller can put in front of an operator."""

    def __init__(self, repo_name: str, url: str, failure: CloneFailure, detail: str, *, verb: str = "clone") -> None:
        super().__init__(f"{verb} of {repo_name} from {url} failed: {failure.value}: {detail}")
        self.failure = failure


def failure_of(stderr: str) -> CloneFailure:
    lowered = stderr.lower()
    return next(
        (failure for failure, markers in _STDERR_MARKERS if any(m in lowered for m in markers)), CloneFailure.OTHER
    )


def ensure_clone(clone_root: Path, repo_name: str, overlay: "OverlayBase | None" = None) -> Path | None:
    """:func:`ensure_clone_or_refuse` for a caller that reads a refusal as a :func:`find_clone_path` miss: logged."""
    try:
        return ensure_clone_or_refuse(clone_root, repo_name, overlay)
    except CloneRefusedError as refused:
        logger.warning("%s", refused)
        return None


def ensure_clone_or_refuse(clone_root: Path, repo_name: str, overlay: "OverlayBase | None") -> Path | None:
    """The source clone for *repo_name*, cloned from the remote *overlay* declares when absent; ``None`` when none is.

    An existing clone is returned untouched, so the host-native path, where the operator's clones are already there,
    pays at most one ``git remote get-url``. Under a name the overlay maps to a project it must be that project's
    checkout: a sibling clone of the same basename, a fork or a clone whose origin was renamed is refused, never used.
    """
    url = overlay.repo_clone_url(repo_name) if overlay is not None else ""
    found = find_clone_path(clone_root, repo_name)
    if found is not None:
        project = overlay.repo_project_paths().get(repo_name, "") if overlay is not None else ""
        if project and not is_checkout_of(found, project):
            raise CloneRefusedError(repo_name, url or project, CloneFailure.TAKEN, str(found))
        return found
    return clone_or_refuse(clone_root, repo_name, url) if url else None


def is_checkout_of(repo: Path, slug: str) -> bool:
    from teatree.utils.git_guard import is_remote_project_path

    return is_remote_project_path(slug) and checkout_origin_project(repo) == slug.casefold()


def checkout_origin_project(repo: Path) -> str:
    from teatree.utils.git_guard import is_remote_project_path

    try:
        project = git.remote_slug(repo=str(repo), checkout_root=True)
    except (CommandFailedError, *SUBPROCESS_UNREACHABLE):
        return ""
    return project.casefold() if is_remote_project_path(project) else ""


@dataclass(frozen=True, slots=True)
class DeclaredGitHubClone:
    name: str
    canonical_path: str

    def under(self, root: Path) -> Path | None:
        """The repository's clone under *root*, made when none is there.

        ``None`` when the directory at its canonical place has another origin, so nothing is cloned over it.
        """
        project = f"{FORGE_HOSTS['github']}/{self.canonical_path}"
        canonical = clone_candidates(root, self.canonical_path)
        for clone in dict.fromkeys([*canonical, *clone_candidates(root, self.name)]):
            if repository_of(git.remote_url(repo=str(clone))).casefold() == project:
                return clone
        if canonical:
            return None
        return clone_or_refuse(root, self.canonical_path, f"https://{project}.git")


def git_common_clone_dir(wt_path: str) -> Path | None:
    """Git's backing clone for a recorded path, before any checkout-liveness check."""
    if not wt_path.strip() or not Path(wt_path).is_dir():
        return None
    common = git.run(repo=wt_path, args=["rev-parse", "--git-common-dir"])
    if not common:
        return None
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = (Path(wt_path) / common_path).resolve()
    return common_path.parent


def clone_or_refuse(
    clone_root: Path,
    repo_name: str,
    url: str,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = CLONE_TIMEOUT_SECONDS,
) -> Path:
    """The source clone for *repo_name*, cloned from *url* when absent; a :class:`CloneRefusedError` says why not.

    The destination is the LITERAL ``clone_root / repo_name`` because that is the
    first path :func:`find_clone_path` probes, so the next lookup resolves without
    the one-level basename scan. A slug-shaped ``repo_name`` (``owner/repo``)
    therefore lands at ``clone_root/owner/repo``, which is the namespaced layout
    that scan exists to support.

    A destination that already exists but is not a checkout (an interrupted clone
    left a partial tree) is refused rather than cloned over: ``git clone`` fails on
    a non-empty directory anyway, and silently removing a directory teatree did not
    create is not a call this function gets to make.
    """
    if found := find_clone_path(clone_root, repo_name):
        return found
    return clone_at_destination(clone_root, repo_name, url, env=env, timeout=timeout)


def clone_at_destination(
    clone_root: Path,
    repo_name: str,
    url: str,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = CLONE_TIMEOUT_SECONDS,
) -> Path:
    destination = path_under_root(clone_root, repo_name)
    if destination is None:
        detail = f"{repo_name!r} is not a path under {clone_root}"
        raise CloneRefusedError(repo_name, url, CloneFailure.OUTSIDE_ROOT, detail)
    if destination.exists():
        detail = f"{destination} already exists; remove or repair it, then retry"
        raise CloneRefusedError(repo_name, url, CloneFailure.BLOCKED, detail)

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CloneRefusedError(repo_name, url, CloneFailure.DISK, str(error)) from error
    logger.info("No local clone for %s — cloning %s into %s", repo_name, url, destination)
    lane = _read_lane(destination, url) if env is None else None
    try:
        result = run_allowed_to_fail(
            ["git", *(lane.options() if lane else ()), "clone", "--quiet", url, str(destination)],
            expected_codes=None,
            env=lane.env(git_env_non_interactive()) if lane else (dict(env) if env is not None else None),
            timeout=timeout,
        )
    except TimeoutExpired as error:
        raise CloneRefusedError(repo_name, url, CloneFailure.TIMEOUT, f"no answer within {timeout:g}s") from error
    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise CloneRefusedError(repo_name, url, failure_of(stderr), stderr[:_DETAIL_CHARS])

    return destination


def fetch_or_refuse(
    checkout: Path,
    repo_name: str,
    url: str,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = CLONE_TIMEOUT_SECONDS,
) -> None:
    """Fetch the branches and tags of *checkout*'s origin; a :class:`CloneRefusedError` says why not."""
    lane = _read_lane(checkout, url) if env is None else None
    try:
        result = run_allowed_to_fail(
            ["git", "-C", str(checkout), *(lane.options() if lane else ()), "fetch", "--quiet", "--tags", "origin"],
            expected_codes=None,
            env=lane.env(git_env_non_interactive()) if lane else dict(env or git_env_non_interactive()),
            timeout=timeout,
        )
    except TimeoutExpired as error:
        detail = f"no answer within {timeout:g}s"
        raise CloneRefusedError(repo_name, url, CloneFailure.TIMEOUT, detail, verb="fetch") from error
    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise CloneRefusedError(repo_name, url, failure_of(stderr), stderr[:_DETAIL_CHARS], verb="fetch")


def _read_lane(destination: Path, url: str) -> GitHubReadLane | None:
    """The read lane for a GitHub clone into the clone root or teatree's data; none where it cannot be decided."""
    try:
        trusted = any(destination.resolve().is_relative_to(root.resolve()) for root in (clone_root(), data_dir_root()))
    except OSError:
        return None
    return GitHubReadLane() if trusted and GitHubReadLane.admits(url) else None
