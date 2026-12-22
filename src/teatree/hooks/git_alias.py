"""Read one git alias as a checkout's own git would expand it: ``git config --get alias.<name>``."""

import os
import shutil
from collections.abc import Callable
from pathlib import Path

from teatree.hooks.whole_tree_discard_detect import AliasUnreadable, CheckoutUnresolved
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_allowed_to_fail

_SEARCH_PATH = (os.environ.get("PATH", ""), "/usr/local/bin", "/usr/bin", "/bin")
_TIMEOUT_SECONDS = 5.0
_NOT_SET = 1


def alias_reader(cwd: str) -> Callable[[str, str], str | None]:
    """The reader of aliases for commands run from *cwd*; ``-C`` directories are taken from there."""

    def read(directory: str, name: str) -> str | None:
        search = os.pathsep.join(_SEARCH_PATH)
        binary = shutil.which("git", path=search)
        if binary is None:
            msg = "git is not on PATH"
            raise AliasUnreadable(msg)
        if shutil.which(f"git-{name}", path=search):
            return None
        if any(sign in directory for sign in "$`"):
            msg = f"{directory} is only known when the shell runs"
            raise CheckoutUnresolved(msg)
        where = (Path(cwd) if cwd else Path.cwd()) / Path(directory).expanduser()
        if not where.is_dir():
            msg = f"{where} is not a directory"
            raise CheckoutUnresolved(msg)
        try:
            result = run_allowed_to_fail(
                [binary, "-C", str(where), "config", "--get", f"alias.{name}"],
                expected_codes=(0, _NOT_SET),
                timeout=_TIMEOUT_SECONDS,
            )
        except (CommandFailedError, OSError, TimeoutExpired) as exc:
            raise AliasUnreadable(type(exc).__name__) from exc
        return result.stdout.strip() if result.returncode == 0 else None

    return read
