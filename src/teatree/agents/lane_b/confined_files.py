"""Open a file under the run's checkout one path component at a time: through no link, and only a regular file."""

import contextlib
import errno
import os
import stat
from pathlib import Path
from typing import BinaryIO

from teatree.agents.lane_b.tool_errors import ToolInputError
from teatree.agents.skill_files import NO_SKILL_FILES, SkillFileIndex

_NOT_FOLLOWED = frozenset({errno.ELOOP, errno.ENOTDIR, errno.ENXIO, errno.EMLINK})
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)


class LinkInPathError(ToolInputError, ValueError):
    """A component of the path is a link, or the target is not a regular file: nothing was opened."""


class OutsideEveryRootError(ToolInputError, ValueError):
    """The path is under no root this run may open, and no registered skill file: nothing was opened."""


def file_tools_confined() -> bool:
    return os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")


def _open_component(name: str, flags: int, *, dir_fd: int, mode: int = 0o666) -> int:
    try:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in _NOT_FOLLOWED:
            msg = f"{name!r} is a link or not a regular file; the path is refused"
            raise LinkInPathError(msg) from exc
        raise


def _holding_directory(root: Path, relative: Path, *, create: bool) -> int:
    directory = os.open(root, _DIRECTORY)
    try:
        for name in relative.parts[:-1]:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, dir_fd=directory)
            child = _open_component(name, _DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def _open_regular(root: Path, relative: Path, flags: int, *, create: bool = False, mode: int = 0o666) -> int:
    directory = _holding_directory(root, relative, create=create)
    try:
        descriptor = _open_component(relative.name, flags, dir_fd=directory, mode=mode)
    finally:
        os.close(directory)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        msg = f"{str(relative)!r} is not a regular file; the path is refused"
        raise LinkInPathError(msg)
    return descriptor


class ConfinedFiles:
    """The files under *root*, opened only through paths whose every component is a plain directory entry."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def holds(self, resolved: Path) -> bool:
        return self.root in resolved.parents

    def reader(self, resolved: Path) -> BinaryIO:
        return os.fdopen(_open_regular(self.root, resolved.relative_to(self.root), os.O_RDONLY), "rb")

    def write_bytes(self, resolved: Path, data: bytes, *, mode: int = 0o666) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        descriptor = _open_regular(self.root, resolved.relative_to(self.root), flags, create=True, mode=mode)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)


class ConfinedRoots:
    """The one choice of opener: a path opens through the confined files of the root that holds it, or not at all.

    A registered skill file is the single path opened any other way. The index it comes from is built in
    :func:`~teatree.agents.lane_b.toolsets.build_lane_b_toolsets` from the harness skills directories and holds
    only regular files that are not links.
    """

    def __init__(
        self, write_root: Path | None, read_roots: tuple[Path, ...] = (), skill_files: SkillFileIndex = NO_SKILL_FILES
    ) -> None:
        self._writable = [] if write_root is None else [ConfinedFiles(write_root)]
        self._readable = [*self._writable, *(ConfinedFiles(root) for root in read_roots)]
        self._skill_files = skill_files

    def holding(self, resolved: Path, *, writing: bool = False) -> ConfinedFiles:
        roots = self._writable if writing else self._readable
        if (held := next((files for files in roots if files.holds(resolved)), None)) is None:
            msg = f"{str(resolved)!r} is under no root this run may open"
            raise OutsideEveryRootError(msg)
        return held

    def reader(self, resolved: Path) -> BinaryIO:
        try:
            return self.holding(resolved).reader(resolved)
        except OutsideEveryRootError:
            if not self._skill_files.registers(resolved):
                raise
            return resolved.open("rb")

    def read_text(self, resolved: Path) -> str:
        with self.reader(resolved) as handle:
            return handle.read().decode("utf-8")

    def write_text(self, resolved: Path, content: str) -> None:
        self.write_bytes(resolved, content.encode("utf-8"))

    def write_bytes(self, resolved: Path, data: bytes, *, mode: int = 0o666) -> None:
        self.holding(resolved, writing=True).write_bytes(resolved, data, mode=mode)
