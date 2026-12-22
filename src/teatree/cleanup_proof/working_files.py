"""The files a checkout holds that nothing else does: changed, untracked, and ignored but not regenerable."""

import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path

from teatree.cleanup_proof import generated_files
from teatree.core.cleanup.artifact_lock import artifact_name_pattern
from teatree.core.cleanup.artifact_rebuild import unrebuildable_reason
from teatree.core.cleanup.ignored_files import ORCHESTRATION_DEBRIS_PREFIXES, is_tool_regenerable
from teatree.core.worktree.worktree_env import EnvrcProvenance
from teatree.utils import git

CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
MAX_FILES_EXAMINED = 5000
INDEX_TAG_PREFIX_LENGTH = 2


@dataclass(frozen=True, slots=True)
class IgnoredFiles:
    """The ignored files no rule can regenerate; ``oversized`` when the examination hit its bound."""

    unproven: tuple[str, ...] = ()
    oversized: bool = False


def base_revision(checkout: Path) -> str:
    """The revision the checkout's work is measured against: ``HEAD``, else the tip it last pointed at, else ``""``."""
    if git.check(repo=str(checkout), args=["rev-parse", "--verify", "--quiet", "HEAD"]):
        return "HEAD"
    return git.recovered_head_sha_after_ref_gone(str(checkout)) or ""


def changed_paths(checkout: Path, base: str) -> list[str]:
    """Tracked files that differ from ``base`` plus untracked ones, ignored files excluded."""
    tracked = git.run_strict_verbatim(repo=str(checkout), args=["diff", "--name-only", "--no-renames", "-z", base])
    staged = git.run_strict_verbatim(
        repo=str(checkout), args=["diff", "--cached", "--name-only", "--no-renames", "-z", base]
    )
    untracked = git.run_strict_verbatim(repo=str(checkout), args=["ls-files", "-z", "--others", "--exclude-standard"])
    flagged = _changed_flagged_paths(checkout, base)
    return sorted(
        {path for path in (*tracked.split("\0"), *staged.split("\0"), *untracked.split("\0"), *flagged) if path}
    )


def unproven_ignored(checkout: Path) -> IgnoredFiles:
    """Ignored files that are not core debris, symlinks, tool output, or inside a rebuildable tree.

    Tool output (bytecode, coverage data, the pytest, ruff and mypy caches, the worktree's ``.t3-cache``) is
    recreated by any run, so it never keeps a checkout; changed, untracked and unpushed work is judged elsewhere.
    """
    listed = git.run_strict_verbatim(
        repo=str(checkout), args=["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"]
    )
    pending = [checkout / entry for entry in listed.split("\0") if entry]
    unproven: list[str] = []
    examined = 0
    while pending and examined <= MAX_FILES_EXAMINED:
        path = pending.pop()
        relative = path.relative_to(checkout).as_posix()
        if is_exact_regenerable_debris(path, checkout) or (not path.is_symlink() and is_tool_regenerable(relative)):
            continue
        if path.is_symlink():
            if _is_exact_debris_name(relative):
                unproven.append(relative)
            continue
        if path.is_dir():
            if not _is_regenerable_tree(path, checkout):
                pending.extend(sorted(path.iterdir()))
            continue
        examined += 1
        if not (
            (relative == ".envrc" and EnvrcProvenance.is_generated(checkout))
            or generated_files.file_matches_record(checkout, path)
            or _is_bytecode_beside_its_source(path)
            or _is_under_regenerable_tree(path, checkout)
        ):
            unproven.append(relative)
    return IgnoredFiles(tuple(sorted(unproven)), oversized=bool(pending))


def is_exact_regenerable_debris(path: Path, checkout: Path) -> bool:
    try:
        relative = path.relative_to(checkout).as_posix()
    except ValueError:
        return False
    return (
        not path.is_symlink()
        and path.is_file()
        and _is_exact_debris_name(relative)
        and not git.check(repo=str(checkout), args=["ls-files", "--error-unmatch", "--", relative])
    )


def _is_exact_debris_name(relative: str) -> bool:
    return relative in ORCHESTRATION_DEBRIS_PREFIXES


def _changed_flagged_paths(checkout: Path, base: str) -> list[str]:
    listed = git.run_strict_verbatim(repo=str(checkout), args=["ls-files", "-v", "-z"])
    changed: list[str] = []
    for entry in listed.split("\0"):
        if not entry:
            continue
        if len(entry) <= INDEX_TAG_PREFIX_LENGTH or entry[1] != " ":
            message = "git returned an unreadable index-tag entry"
            raise OSError(message)
        if entry[0] == "H":
            continue
        path = entry[2:]
        indexed = git.run_strict(repo=str(checkout), args=["rev-parse", "--verify", f":{path}"])
        based = git.run(repo=str(checkout), args=["rev-parse", "--verify", f"{base}:{path}"])
        if indexed != based:
            changed.append(path)
            continue
        indexed = indexed or based
        working = git.run_strict(repo=str(checkout), args=["hash-object", f"--path={path}", "--", path])
        if working != indexed:
            changed.append(path)
    return changed


def _is_regenerable_tree(directory: Path, checkout: Path) -> bool:
    return _carries_cachedir_signature(directory) or (
        artifact_name_pattern(directory.name) is not None and not unrebuildable_reason(directory, checkout=checkout)
    )


def _carries_cachedir_signature(directory: Path) -> bool:
    try:
        with (directory / "CACHEDIR.TAG").open("rb") as tag:
            return tag.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False


def _is_bytecode_beside_its_source(path: Path) -> bool:
    if path.suffix != ".pyc":
        return False
    try:
        if Path(importlib.util.source_from_cache(str(path))).is_file():
            return True
    except ValueError:
        pass
    marker = f".{sys.implementation.cache_tag}-pytest-"
    stem, found, _version = path.name.partition(marker)
    return bool(found) and (path.parent.parent / f"{stem}.py").is_file()


def _is_under_regenerable_tree(path: Path, checkout: Path) -> bool:
    for parent in path.parents:
        if parent == checkout:
            return False
        if _is_regenerable_tree(parent, checkout):
            return True
    return False
