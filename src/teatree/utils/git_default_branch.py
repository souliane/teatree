"""The default branch of a checkout, and what a caller that cannot read it falls back to."""

import logging

from teatree.utils.default_branches import PROBED_DEFAULT_BRANCHES
from teatree.utils.git_run import check, run
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)


def origin_head_branch(repo: str = ".") -> str | None:
    ref = run(repo=repo, args=["symbolic-ref", "refs/remotes/origin/HEAD"])
    return ref.removeprefix("refs/remotes/origin/") or None


def default_branch(repo: str = ".") -> str:
    branch = origin_head_branch(repo)
    if branch:
        return branch

    for candidate in PROBED_DEFAULT_BRANCHES:
        if check(repo=repo, args=["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{candidate}"]):
            return candidate

    msg = f"Could not detect default branch for {repo}"
    raise RuntimeError(msg)


def default_branch_or_empty(repo: str = ".") -> str:
    """The default branch of *repo*, or ``""`` when it cannot be read."""
    try:
        return default_branch(repo)
    except (CommandFailedError, RuntimeError, ValueError, OSError):
        return ""


def origin_default_branch_or_main(repo: str = ".") -> str:
    """``origin/<default branch>`` of *repo*, or ``origin/main`` when its default branch cannot be read."""
    return f"origin/{default_branch_or_empty(repo) or 'main'}"


def origin_default_branch_or_local_main(repo: str = ".") -> str:
    """``origin/<default branch>`` of *repo*, or the local ``main`` when its default branch cannot be read."""
    if default := default_branch_or_empty(repo):
        return f"origin/{default}"
    logger.debug("the origin default branch of %s cannot be read; the local main stands in", repo)
    return "main"
