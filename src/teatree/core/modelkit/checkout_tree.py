"""A checkout's working tree as a git tree object, built without touching its index, HEAD or branches."""

import hashlib
import logging
import os
import subprocess  # noqa: S404 — only TimeoutExpired referenced; shell-outs go through teatree.utils.run
import tempfile
from pathlib import Path

from teatree.utils import git_run
from teatree.utils.env import environ
from teatree.utils.local_settings import is_local_setting
from teatree.utils.run import run_allowed_to_fail

logger = logging.getLogger(__name__)

_GIT_TIMEOUT = 15
#: Names read from a listing are paths, never pathspec magic or globs.
_LITERAL = ("--literal-pathspecs",)
_FROM_STDIN = ("--pathspec-from-file=-", "--pathspec-file-nul")


def _listed(repo: Path, args: list[str], env: dict[str, str], stdin: str = "") -> str | None:
    try:
        result = run_allowed_to_fail(
            ["git", "-C", str(repo), "--no-optional-locks", *args],
            expected_codes=None,
            env=env,
            stdin_text=stdin,
            timeout=_GIT_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return result.stdout if result.returncode == 0 else None


def _staged(repo: Path, args: list[str], env: dict[str, str]) -> str | None:
    return None if (listed := _listed(repo, args, env)) is None else listed.strip()


def carried_untracked(repo: Path, env: dict[str, str] | None = None) -> list[str]:
    """The untracked files git does not ignore and no machine keeps as its own settings; the rest are logged by name."""
    listed = _listed(repo, ["ls-files", "-z", "--others", "--exclude-standard"], env or environ())
    if listed is None:
        logger.warning("The untracked files of %s could not be listed, so none is carried", repo)
        return []
    untracked = [path for path in listed.split("\0") if path]
    if left := [path for path in untracked if is_local_setting(path)]:
        logger.warning("Local settings of %s are not carried: %s", repo, ", ".join(left))
    return [path for path in untracked if not is_local_setting(path)]


def _added_local(repo: Path, env: dict[str, str]) -> list[str] | None:
    selection = git_run.read_only_diff("--cached", "--name-only", "--no-renames", "--diff-filter=A", "-z", "HEAD")
    added = _listed(repo, selection, env)
    return None if added is None else [path for path in added.split("\0") if path and is_local_setting(path)]


def stage_carried(repo: Path, env: dict[str, str] | None = None) -> bool:
    """Stage, in the index *env* names, the tracked changes and the carried untracked files; ``False`` if git refuses.

    A local setting already staged as new is taken out again and named; one still staged after that refuses.
    """
    env = env or environ()
    if _staged(repo, ["add", "-u"], env) is None:
        return False
    carried = carried_untracked(repo, env)
    if carried and _listed(repo, [*_LITERAL, "add", *_FROM_STDIN], env, "\0".join(carried)) is None:
        return False
    if (staged_local := _added_local(repo, env)) is None:
        return False
    if staged_local:
        logger.warning("Local settings staged in %s are not carried: %s", repo, ", ".join(staged_local))
        if _listed(repo, [*_LITERAL, "rm", "--cached", "-q", *_FROM_STDIN], env, "\0".join(staged_local)) is None:
            return False
    return _added_local(repo, env) == []


def working_tree(repo: Path, head: str) -> str:
    """The tree of *head* plus what :func:`stage_carried` stages from *repo*; ``""`` when git refuses."""
    named = hashlib.sha256(str(repo.resolve()).encode()).hexdigest()[:16]
    tmp_index = Path(tempfile.gettempdir()) / f"t3-tree-index-{os.getpid()}-{named}"
    env = {**environ(), "GIT_INDEX_FILE": str(tmp_index)}
    try:
        if _staged(repo, ["read-tree", head], env) is None or not stage_carried(repo, env):
            return ""
        return _staged(repo, ["write-tree"], env) or ""
    finally:
        tmp_index.unlink(missing_ok=True)


def is_dirty(repo: Path) -> bool:
    """Whether *repo* holds a change or an untracked file that is not ignored; raises when git cannot tell."""
    return bool(git_run.run_strict(repo=str(repo), args=["status", "--porcelain", "--untracked-files=all"]))
