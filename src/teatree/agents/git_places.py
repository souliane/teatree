"""Git's own places: its directory, the hooks it runs and the settings that name them, and what a word may reach.

Every screen asks here whether a path is a hook place, so the coordinator's safety-hook test and the agent run's deny
list never disagree on one.
"""

import os
import posixpath
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path, PurePath

from teatree.utils.git_containment.process import NOWHERE
from teatree.utils.git_run import run

GIT_DIRECTORY = ".git"
HOOKS = "hooks"
#: A repository's git directory, or a linked worktree's or a submodule's below it.
_GIT_DIR = r"(^|/)\.git/(?:(?:worktrees|modules)/.+/)?"
#: Where git keeps its hooks and the settings that can name others: its hooks and info, its config, a user's config.
GIT_HOOK_PLACE = re.compile(
    rf"{_GIT_DIR}(hooks|info)(/|$)|{_GIT_DIR}config(\.worktree)?$|(^|/)\.gitconfig$|(^|/)\.config/git/config$"
)
#: What makes a word known only at run time: a variable or a substitution, whose value may hold a ``/``.
_SPANNING = re.compile(r"[$`]")
_BRACE_EXPANSION = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
_HOME = "~"
#: What ``layout`` asks ``git rev-parse`` for, one answer per line; the last is missing inside a git directory.
_ASKED = ("--absolute-git-dir", "--git-common-dir", "--show-toplevel")
_ANSWERED_ANYWHERE = 2


def in_git_directory(path: str | PurePath) -> bool:
    """Whether *path* is a git directory, a worktree's ``.git`` file, or lies inside one."""
    return GIT_DIRECTORY in PurePath(path).parts


def in_hooks(path: Path, hooks: Collection[Path]) -> bool:
    """Whether *path*, as written or with links resolved, lies in one of *hooks* or in a ``.git/hooks``."""
    for spelling in dict.fromkeys((path, Path(os.path.realpath(path)))):
        if any(spelling.is_relative_to(directory) for directory in hooks):
            return True
        if any(above.name == HOOKS and above.parent.name == GIT_DIRECTORY for above in (spelling, *spelling.parents)):
            return True
    return False


def is_hook_place(path: str | Path, hooks: Collection[Path] = ()) -> bool:
    """Whether *path* is a hook git runs, one of *hooks*, or a git setting that may name other hooks."""
    return GIT_HOOK_PLACE.search(str(path)) is not None or in_hooks(Path(path), hooks)


@dataclass(frozen=True, slots=True)
class GitLayout:
    """Where git says one directory's work tree, git directory and hooks are; ``None`` outside a repository."""

    top: Path | None = None
    git_dir: Path | None = None
    hooks: Path | None = None


def layout(base: Path) -> GitLayout:
    """Git's own reading of *base*, its settings followed: work tree (none inside a git directory), directory, hooks."""
    if not base.is_dir():
        return GitLayout()
    found = run(repo=str(base), args=["rev-parse", *_ASKED]).splitlines()
    if len(found) < _ANSWERED_ANYWHERE:
        return GitLayout()
    top = found[_ANSWERED_ANYWHERE] if len(found) == len(_ASKED) else ""
    hooks = _hooks_directory(base, Path(top or found[0]), common=base / found[1])
    return GitLayout(Path(os.path.realpath(top)) if top else None, Path(os.path.realpath(found[0])), hooks)


def _hooks_directory(base: Path, run_from: Path, *, common: Path) -> Path:
    """The hooks a commit in *base* runs: the last directory its settings name, else the clone's own.

    A deployed role reads every repository with the hooks pinned to nowhere, which says nothing about the repository.
    """
    named = run(repo=str(base), args=["config", "--type=path", "--get-all", "core.hooksPath"]).splitlines()
    set_here = [directory for directory in named if directory != NOWHERE]
    return Path(os.path.realpath(run_from / set_here[-1] if set_here else common / HOOKS))


def hook_directories(bases: Iterable[Path]) -> frozenset[Path]:
    """The hooks directory git runs, its own setting followed, for each place a command may run in."""
    return frozenset(found for base in bases if (found := layout(base).hooks) is not None)


class Reach(Enum):
    """How far a word may reach a place: not at all, a directory above it, the place itself, or a path inside it."""

    NONE = "none"
    ABOVE = "above"
    AT = "at"
    INSIDE = "inside"


def reaches(word: str, base: Path, place: Path, *, home: Path) -> Reach:
    """How far *word*, read from *base*, may reach *place*, each part known only at run time taken as anything.

    A glob or a brace stays in its own path component; a variable or a substitution may hold a ``/``, so from the
    first one on the word may reach anything its literal start allows.
    """
    target = place.parts
    pieces = _pieces(word, base, home)
    for index, piece in enumerate(pieces):
        if index >= len(target):
            return Reach.INSIDE
        if _SPANNING.search(piece):
            start = _SPANNING.split(piece, maxsplit=1)[0]
            return Reach.AT if fnmatchcase(target[index], f"{_glob(start)}*") else Reach.NONE
        if not fnmatchcase(target[index], _glob(piece)):
            return Reach.NONE
    return Reach.AT if len(pieces) == len(target) else Reach.ABOVE


def _pieces(word: str, base: Path, home: Path) -> list[str]:
    """*word*'s path components from the root, ``.`` and ``..`` taken lexically up to its first run-time part."""
    if word == _HOME or word.startswith(f"{_HOME}/"):
        word = f"{home}{word[1:]}"
    elif not word.startswith("/") and not _SPANNING.match(word):
        word = f"{base}/{word}"
    if (spanning := _SPANNING.search(word)) is None:
        return list(PurePath(posixpath.normpath(word)).parts)
    directory = word[: word.rfind("/", 0, spanning.start()) + 1]
    fixed = list(PurePath(posixpath.normpath(directory)).parts) if directory else []
    return [*fixed, word[len(directory) :].split("/")[0]]


def _glob(piece: str) -> str:
    return _BRACE_EXPANSION.sub("*", piece)
