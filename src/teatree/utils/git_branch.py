"""Branch and ref discovery: diff base, merged-state, current branch, HEAD.

The branch/ref-shaped partition of :mod:`teatree.utils.git`. Every function
here resolves or mutates a branch/ref by shelling out through the
:mod:`teatree.utils.git_run` runners; the changed-path reader takes raw bytes so a path keeps every byte.
"""

import os
import re
from enum import Enum

from teatree.utils.git_default_branch import origin_default_branch_or_main
from teatree.utils.git_remote_ops import RemoteRefListing, config_value
from teatree.utils.git_run import _in, check, run, run_strict, run_with_status
from teatree.utils.run import run_checked_bytes

DETACHED_HEAD = "HEAD"

DIFF_BASE_ENV = "T3_DIFF_COVERAGE_BASE"
DIFF_BASE_CONFIG_KEY = "teatree.targetBranch"

_RAW_SHA = re.compile(r"\A[0-9a-f]{7,40}\Z")


class RefPresence(Enum):
    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"


def show_ref(repo: str, ref: str) -> RefPresence:
    try:
        result = run_with_status(repo=repo, args=["show-ref", "--verify", "--quiet", ref])
    except OSError:
        return RefPresence.UNKNOWN
    return {0: RefPresence.PRESENT, 1: RefPresence.ABSENT}.get(result.returncode, RefPresence.UNKNOWN)


def _local_ref_presence(repo: str, branch: str) -> RefPresence:
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        presence = show_ref(repo, ref)
        if presence is not RefPresence.ABSENT:
            return presence
    return RefPresence.ABSENT


def ref_presence(repo: str, branch: str, listing: RemoteRefListing) -> RefPresence:
    local = _local_ref_presence(repo, branch)
    if local is not RefPresence.ABSENT:
        return local
    if listing.heads is None:
        return RefPresence.UNKNOWN
    return RefPresence.PRESENT if branch in listing.heads else RefPresence.ABSENT


def resolve_diff_base(repo: str = ".") -> str:
    """Resolve the ref the per-diff gates diff against (BLUEPRINT §17.6.3).

    A hardcoded ``origin/main`` grades every commit as new whenever the branch's
    real base is NOT ``main`` — a ``master``-default repo, or a fork whose
    integration branch is ahead of a stale ``main`` — so the whole history diffs
    as uncovered. Resolution order:

    1. ``T3_DIFF_COVERAGE_BASE`` — the per-invocation override.
    2. the ``teatree.targetBranch`` git config — the branch every PR in this
        checkout targets. A fork whose work lands on an integration branch
        declares it here, and it is the same key the main-clone commit guard
        reads, so one declaration serves both.
    3. the repo's ACTUAL default branch (``origin/HEAD``), so a ``master``-default
        repo resolves ``origin/master`` rather than a nonexistent ``origin/main``.
    4. ``origin/main`` only as the last-resort fallback (default branch unresolvable).

    A configured value from either of the first two rungs is qualified the same
    way: a bare name becomes ``origin/<name>``; an already-qualified ref
    (``origin/…`` / ``refs/…``) or a raw SHA passes through untouched.
    """
    configured = os.environ.get(DIFF_BASE_ENV, "").strip() or config_value(repo, DIFF_BASE_CONFIG_KEY).strip()
    if configured:
        return _qualify(configured)
    return origin_default_branch_or_main(repo)


def changed_files(repo: str = ".", base: str = "", *, head: str = "HEAD", deleted_only: bool = False) -> list[str]:
    """Return paths changed at *head* vs *base* (default: the resolved diff base).

    *deleted_only* keeps the paths the diff itself records as deleted. Raises ``CommandFailedError`` when git
    cannot diff, so a failed read never reads as "no changes".
    """
    only = ["--diff-filter=D"] if deleted_only else []
    diff_range = f"{base or resolve_diff_base(repo)}...{head}"
    out = run_checked_bytes(_in(repo, ["diff", "--name-only", "-z", "--no-renames", *only, diff_range, "--"])).stdout
    return [os.fsdecode(path) for path in out.split(b"\0") if path]


def _qualify(ref: str) -> str:
    if ref.startswith(("origin/", "refs/")) or _RAW_SHA.match(ref):
        return ref
    return f"origin/{ref}"


def branch_merged(repo: str, branch: str, target: str = "origin/main") -> bool:
    """Lenient: ``False`` when git cannot answer, so only a "keep" may be decided on it."""
    output = run(repo=repo, args=["branch", "--merged", target])
    return any(line.strip() == branch for line in output.splitlines())


def current_branch(repo: str = ".") -> str:
    """Return the branch checked out in ``repo``, or ``DETACHED_HEAD`` when detached.

    ``rev-parse --abbrev-ref HEAD`` resolves the symbolic branch name on a
    branch and the literal string ``HEAD`` (``DETACHED_HEAD``) when the worktree
    is in detached HEAD. The teardown seam uses this to resolve a worktree's
    EFFECTIVE branch from git rather than trusting a possibly-drifted DB
    ``Worktree.branch`` row.

    Lenient: ``""`` when git cannot answer, for display and routing only. A decision
    about work (a guard, a removal, a squash) reads :func:`teatree.utils.git_status.current_branch_strict`.
    """
    return run(repo=repo, args=["rev-parse", "--abbrev-ref", "HEAD"])


def head_sha(repo: str = ".") -> str:
    """Return the full 40-char SHA of ``HEAD`` (the code-under-test SHA).

    Used by the e2e work-item provenance recorder so a run records
    the *exact* commit it tested, not a branch name that drifts.
    """
    return run_strict(repo=repo, args=["rev-parse", "HEAD"])


def branch_delete(repo: str = ".", branch: str = "") -> bool:
    return check(repo=repo, args=["branch", "-D", branch])
