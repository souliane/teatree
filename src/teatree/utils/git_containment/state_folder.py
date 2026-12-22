"""A folder of the account's own state: made private level by level, and judged before what is in it counts.

What a contained git reads or trusts lies in one of these (the repository copies, the judged configurations, the
quarantine), so no run and no other account may write any level of it.
"""

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from teatree.utils.git_containment.keying import STATE_PARTS, checkouts_root, within

GROUP_OR_OTHER_WRITE: Final = stat.S_IWGRP | stat.S_IWOTH


class StateFolderError(RuntimeError):
    """The account has no private folder of its own to keep this in."""


def state_folder(name: str, env: Mapping[str, str] | None = None) -> Path | None:
    """Where the account keeps *name*, or ``None`` when no absolute ``HOME`` says; nothing is made or read."""
    home = (os.environ if env is None else env).get("HOME", "")
    return Path(home).joinpath(*STATE_PARTS, name) if Path(home).is_absolute() else None


def make_private(folder: Path) -> None:
    """Make every missing level of *folder* below the home with mode 0700, whatever the process's umask is."""
    below_home = [folder, *folder.parents[: len(STATE_PARTS)]]
    for level in reversed(below_home):
        if not os.path.lexists(level):
            level.mkdir(mode=0o700, exist_ok=True)


def own_state_folder(name: str, env: Mapping[str, str] | None = None) -> Path:
    """The folder of *name*, made when missing; refused unless every level is the account's own and private."""
    folder = state_folder(name, env)
    if folder is None:
        msg = f"no absolute HOME names the account's state folder, so {name} has no place"
        raise StateFolderError(msg)
    make_private(folder)
    for level in reversed([folder, *folder.parents[: len(STATE_PARTS)]]):
        status = os.lstat(level)
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & GROUP_OR_OTHER_WRITE:
            msg = f"{level} is not a folder of this account that only it may write"
            raise StateFolderError(msg)
    resolved, checkouts = folder.resolve(), checkouts_root(env).resolve()
    if within(resolved, checkouts) or within(checkouts, resolved):
        msg = f"{resolved} would overlap {checkouts}, where runs write the checkouts"
        raise StateFolderError(msg)
    return folder
