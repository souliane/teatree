"""The user an agent child runs as, the proof that it cannot write the runner's socket directory, and its limits."""

import os
import pwd
import resource
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict


class SeparationError(RuntimeError):
    pass


def forbid_core_files() -> None:
    """No process started from here writes a core file: a crashed build's core lands in the checkout it pins."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class PopenIdentity(TypedDict):
    user: int
    group: int
    extra_groups: NotRequired[list[int]]


@dataclass(frozen=True, slots=True)
class ChildIdentity:
    uid: int
    gid: int

    @classmethod
    def of_user(cls, name: str) -> "ChildIdentity":
        try:
            account = pwd.getpwnam(name)
        except KeyError as exc:
            msg = f"no account named {name!r} for the agent child to run as"
            raise SeparationError(msg) from exc
        return cls(account.pw_uid, account.pw_gid)

    def popen_arguments(self) -> PopenIdentity:
        arguments: PopenIdentity = {"user": self.uid, "group": self.gid}
        if os.geteuid() == 0:
            arguments["extra_groups"] = []
        return arguments

    def can_write(self, directory: Path) -> bool:
        info = directory.stat()
        if info.st_uid == self.uid:
            return bool(info.st_mode & stat.S_IWUSR)
        if info.st_gid == self.gid:
            return bool(info.st_mode & stat.S_IWGRP)
        return bool(info.st_mode & stat.S_IWOTH)

    def require_cannot_write(self, directory: Path) -> None:
        try:
            writable = self.can_write(directory)
        except OSError as exc:
            msg = f"{directory} cannot be read, so it is not known that uid {self.uid} cannot write it: {exc}"
            raise SeparationError(msg) from exc
        if writable:
            msg = f"uid {self.uid} could write {directory}, so a run could plant its own runner socket there"
            raise SeparationError(msg)
