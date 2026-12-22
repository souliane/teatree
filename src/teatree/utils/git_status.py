"""Working-tree status reads and the full-worktree diff capture.

The status/diff partition of :mod:`teatree.utils.git`. Holds the porcelain
status reads (fail-closed) and the data-loss-guard diff capture,
all via the :mod:`teatree.utils.git_run` runners.
"""

import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

from teatree.utils.git_run import _in, git_env_without_overrides, read_only_diff, run_strict, run_strict_verbatim
from teatree.utils.run import run_checked, run_checked_bytes


def _status_environment() -> dict[str, str]:
    return git_env_without_overrides() | {"GIT_OPTIONAL_LOCKS": "0"}


def tracked_paths(repo: str) -> tuple[Path, ...]:
    entries = run_checked_bytes(_in(repo, ["ls-files", "--stage", "-z"]), env=_status_environment()).stdout
    paths: list[Path] = []
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        mode, _, name = entry.partition(b"\t")
        path = Path(repo) / os.fsdecode(name)
        paths.append(path)
        if mode.startswith(b"160000 ") and not path.is_symlink() and (path / ".git").exists():
            paths.append(path / ".git")
            paths.extend(tracked_paths(str(path)))
    return tuple(paths)


def has_tracked_changes(repo: str) -> bool:
    """Staged or unstaged changes to tracked files, untracked ones aside; raises ``CommandFailedError`` if unread."""
    status = run_checked(
        ["git", "-C", repo, "status", "--porcelain", "--untracked-files=no"], env=_status_environment()
    )
    return bool(status.stdout.strip())


def current_branch_strict(repo: str = ".") -> str:
    """``git_branch.current_branch``, raising ``CommandFailedError`` when git cannot answer."""
    return run_strict(repo=repo, args=["rev-parse", "--abbrev-ref", "HEAD"])


def status_porcelain_strict(repo: str = ".") -> str:
    """``git status --porcelain``; a git error (corrupt index, lock, missing dir) raises ``CommandFailedError``.

    There is no lenient status: a status git could not give would read as a clean tree.
    """
    return run_strict(repo=repo, args=["status", "--porcelain"])


def status_porcelain_z_strict(repo: str = ".") -> str:
    """``git status --porcelain -z`` verbatim — NUL-terminated fields, never stripped.

    The text form C-quotes any path holding a space or a quote and renders a
    rename as ``old -> new``, so splitting it yields strings that name no file.
    ``-z`` emits every path raw in its own NUL-terminated field and keeps a
    rename's two endpoints as two adjacent fields. Its records are
    column-fixed (``XY <path>``), which is why — unlike
    :func:`status_porcelain_strict` — the output must NOT be stripped: a leading
    strip would eat the staged column of an unstaged-only entry (``" M path"``)
    and shift every path by one character.

    Fail-closed like :func:`status_porcelain_strict`: a non-zero ``git status``
    raises rather than reading as a clean tree.
    """
    return run_strict_verbatim(repo=repo, args=["status", "--porcelain", "-z"])


def path_diff(repo: str, base: str, path: str, *, context_lines: int = 3) -> str:
    """The diff of *path* from *base* to HEAD, read with none of the checkout's diff settings."""
    return run_strict_verbatim(
        repo=repo, args=read_only_diff(f"--unified={context_lines}", f"{base}...HEAD", "--", path)
    )


def full_worktree_diff(repo: str, base: str = "HEAD", *, also: Sequence[str] = ()) -> str:
    """Return a single patch covering staged, unstaged, AND untracked changes.

    ``git diff HEAD`` alone omits untracked files. Marking them intent-to-add
    (``git add -N``) makes them appear in the diff as new-file hunks (without
    staging their content), so a single ``git apply`` of the returned patch
    restores edits and brand-new files alike. Ignored paths stay out unless the
    caller names them in ``also`` for a salvage bundle.

    Those marks land in a THROWAWAY index (``GIT_INDEX_FILE`` under a scratch
    dir), never ``repo``'s own: the salvage capture runs against
    checkouts that are about to be KEPT, and a live agent working in one would
    otherwise see every untracked file turn "added" under it. Reading is all
    this does, so it is safe on any checkout, live or condemned.

    ``base`` is the revision the working tree is diffed against — ``HEAD`` for
    a normal worktree. A dangling-HEAD worktree (forge post-merge ref deletion)
    has no resolvable ``HEAD`` (``git diff HEAD`` exits 128), so the caller
    passes the recovered tip SHA instead, so the patch still captures the
    genuine uncommitted delta on top of that tip.

    The prefixes are forced explicitly with ``--src-prefix=a/
    --dst-prefix=b/``: ``git diff`` otherwise honours the caller's git config,
    and a user with ``diff.noprefix=true`` (common) would get a patch with no
    ``a/``/``b/`` prefixes that a plain ``git apply`` cannot restore — total
    loss of the captured work, the exact scenario. Forcing the prefixes
    keeps the patch standard and ``git apply``-able regardless of user config.
    """
    with tempfile.TemporaryDirectory(prefix="t3-diff-index-") as scratch:
        env = git_env_without_overrides() | {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        run_checked(["git", "-C", repo, "read-tree", base], env=env)
        run_checked(["git", "-C", repo, "add", "-A", "-N"], env=env)
        if also:
            run_checked(["git", "-C", repo, "add", "-N", "-f", "--", *also], env=env)
        result = run_checked(
            ["git", "-C", repo, "diff", base, "--binary", "--src-prefix=a/", "--dst-prefix=b/"],
            env=env,
        )
    return result.stdout
