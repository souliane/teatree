"""The common git directory a contained git starts with: the checkout's own, but for a copy of its configuration.

The copy lies in the account's state folder, which no run writes. It is judged, and git reads it in place of the
checkout's file (``GIT_COMMON_DIR``), so what the checkout writes later reaches no program. ``info/attributes`` is
left out. A key git itself changes in the copy is written to the checkout once git has exited.
"""

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

from teatree.utils.git_containment.process import run_git
from teatree.utils.git_containment.repository import GuardRefusalError, file_entries
from teatree.utils.git_containment.state_folder import StateFolderError, own_state_folder

COMMON_DIRECTORY: Final = "GIT_COMMON_DIR"
COPIES_DIR: Final = "git-config"
#: These read or write the checkout's own configuration files, or print where they are, and start nothing they name.
READS_THE_CHECKOUTS_FILES: Final = frozenset({"check-attr", "config", "rev-parse", "sparse-checkout", "submodule"})
#: These make another repository, which a common directory in the environment would tie to the one they start in.
MAKES_ANOTHER_REPOSITORY: Final = frozenset({"clone", "init"})
#: The ``git worktree`` verbs that check files out or in; the others only print or edit the registrations.
WORKTREE_VERBS_ON_FILES: Final = frozenset({"add", "remove"})
#: Files git may create or replace through the link, so each is linked whether it exists yet or not.
_ALWAYS_LINKED: Final = ("HEAD", "packed-refs", "shallow")
_COPIED: Final = frozenset({"config", "config.worktree", "info"})
_WORKTREE_CONFIG: Final = "extensions.worktreeConfig"
_NO_SUCH_KEY: Final = 5
_TRUE: Final = frozenset({"true", "yes", "on", "1"})


def reads_a_copy(words: Sequence[str]) -> bool:
    if not words or words[0] in READS_THE_CHECKOUTS_FILES | MAKES_ANOTHER_REPOSITORY:
        return False
    return words[0] != "worktree" or next(iter(words[1:]), "") in WORKTREE_VERBS_ON_FILES


def _regular_bytes(path: Path) -> bytes:
    """The bytes of *path*, ``b""`` for one that does not exist; anything but a regular file is refused."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return b""
    except OSError as exc:
        msg = f"the guard cannot read {path}, which git may read for this repository: {exc}"
        raise GuardRefusalError(msg) from exc
    with os.fdopen(descriptor, "rb") as opened:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            msg = f"{path} is not a regular file, so the guard will not start a git that reads it"
            raise GuardRefusalError(msg)
        return opened.read()


def _grouped(entries: Sequence[tuple[str, str]]) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for name, value in entries:
        values.setdefault(name, []).append(value)
    return values


@dataclass(frozen=True, slots=True)
class JudgedConfig:
    """The directory one contained git is given as its common git directory, and the configuration in it."""

    real: str
    env: Mapping[str, str]
    common: Path
    directory: Path
    copied: bytes
    adds_worktrees: bool = False

    @property
    def config(self) -> Path:
        return self.directory / "config"

    @classmethod
    def of(cls, real: str, directories: tuple[Path, Path], env: Mapping[str, str], words: Sequence[str]) -> Self:
        git_dir, common = directories
        try:
            directory = Path(tempfile.mkdtemp(dir=own_state_folder(COPIES_DIR)))
        except (StateFolderError, OSError) as exc:
            msg = f"the checkout's configuration cannot be kept where only this account writes: {exc}"
            raise GuardRefusalError(msg) from exc
        try:
            if adds_worktrees := words[0] == "worktree":
                (common / "worktrees").mkdir(exist_ok=True)
            names = {entry.name for entry in common.iterdir()} | set(_ALWAYS_LINKED)
            for name in names - _COPIED:
                (directory / name).symlink_to(common / name)
            (directory / "info").mkdir()
            if exclude := _regular_bytes(common / "info" / "exclude"):
                (directory / "info" / "exclude").write_bytes(exclude)
            copied = cls._written(real, env, directory / "config", git_dir, common)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return cls(real, env, common, directory, copied, adds_worktrees)

    @staticmethod
    def _written(real: str, env: Mapping[str, str], target: Path, git_dir: Path, common: Path) -> bytes:
        """The shared configuration and, where git would read it too, this worktree's own, as one file."""
        text = _regular_bytes(common / "config")
        target.write_bytes(text)
        if b"worktreeconfig" not in text.lower():
            return text
        enabled = run_git(real, ["-C", "/"], "config", "--file", str(target), "--bool", _WORKTREE_CONFIG, env=env)
        if enabled.stdout.strip() == b"true":
            text = b"\n".join((text, _regular_bytes(git_dir / "config.worktree")))
            target.write_bytes(text)
        unset = run_git(real, ["-C", "/"], "config", "--file", str(target), "--unset-all", _WORKTREE_CONFIG, env=env)
        if unset.returncode not in {0, _NO_SUCH_KEY}:
            msg = f"the guard cannot read {common / 'config'}, which git may read for this repository"
            raise GuardRefusalError(msg)
        return target.read_bytes()

    def bare_options(self, git_dir: Path, entries: Sequence[tuple[str, str]]) -> list[str]:
        """What tells git the repository has no work tree: git given a common directory reads no ``core.bare``."""
        said = [value.lower() for name, value in entries if name == "core.bare"]
        return (
            ["--git-dir", str(git_dir), "--bare"] if git_dir == self.common and said[-1:] and said[-1] in _TRUE else []
        )

    def close(self, *, keep_changes: bool) -> None:
        """Remove the directory; with *keep_changes*, first write what git changed in it to the checkout."""
        try:
            self._link_worktrees_to_the_checkout()
            if keep_changes:
                self._keep_new_files()
                if _regular_bytes(self.config) != self.copied:
                    self._keep_changed_keys()
        finally:
            shutil.rmtree(self.directory, ignore_errors=True)

    def _link_worktrees_to_the_checkout(self) -> None:
        """Older gits write the common directory they were given into the ``.git`` file of a worktree they add."""
        if not self.adds_worktrees:
            return
        given = str(self.directory.resolve())
        for registered in self.common.glob("worktrees/*/gitdir"):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                link = Path(registered.read_text(encoding="utf-8").strip())
                if not link.is_symlink() and given in (text := link.read_text(encoding="utf-8")):
                    link.write_text(text.replace(given, str(self.common)), encoding="utf-8")

    def _keep_new_files(self) -> None:
        for entry in self.directory.iterdir():
            if entry.is_symlink() or entry.name in _COPIED or os.path.lexists(self.common / entry.name):
                continue
            with contextlib.suppress(OSError):
                shutil.move(entry, self.common / entry.name)

    def _keep_changed_keys(self) -> None:
        judged = self.directory / "judged"
        judged.write_bytes(self.copied)
        before = _grouped(file_entries(self.real, judged, self.env))
        after = _grouped(file_entries(self.real, self.config, self.env))
        target = ["config", "--file", str(self.common / "config")]
        for name in dict.fromkeys([*before, *after]):
            if before.get(name) == after.get(name):
                continue
            if name in before:
                run_git(self.real, ["-C", "/"], *target, "--unset-all", name, env=self.env)
            for value in after.get(name, []):
                run_git(self.real, ["-C", "/"], *target, "--add", name, value, env=self.env)
