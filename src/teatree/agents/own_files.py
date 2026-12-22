"""A file the run's own repository tracks is the work's own, not a credential the box keeps, while it stays in place."""

import os
from dataclasses import dataclass
from pathlib import Path

from teatree.agents.coordinator_commands import strict_commands
from teatree.agents.coordinator_limit_rules import CREDENTIAL_PLACE, sends_out
from teatree.agents.coordinator_shell import Unresolvable, is_literal_path
from teatree.utils.git_run import check, run

_PARENT = ".."
_HOME = "~"


def kept_in_place(command: str) -> bool:
    """Whether *command* keeps a file where it is: one plain command, sending nothing out.

    A chain, a pipe, a wrapper or a script could make, move or link a file first, or carry its text off the machine.
    """
    parts = strict_commands(command)
    return not isinstance(parts, Unresolvable) and len(parts) == 1 and not sends_out(command)


def is_tracked_file(word: str, cwd: str) -> bool:
    """Whether *word*, a literal path from *cwd* with no ``..``, names through no link a file the work tree tracks."""
    plain = cwd and is_literal_path(word) and not word.startswith(_HOME) and _PARENT not in Path(word).parts
    top = run(repo=cwd, args=["rev-parse", "--show-toplevel"]) if plain else ""
    if not top:
        return False
    root = Path(os.path.realpath(top))
    joined = os.path.normpath(_from_the_run(Path(word), cwd))
    path = Path(joined)
    if os.path.realpath(joined) != joined or not path.is_relative_to(root) or path == root:
        return False
    pathspec = ["--literal-pathspecs", "ls-files", "--error-unmatch", "--", str(path.relative_to(root))]
    return check(repo=str(root), args=pathspec)


@dataclass(frozen=True, slots=True)
class BoxCredentialPlaces:
    """Where the box keeps credentials, less a file the run's repository tracks while the call keeps it in place.

    *in_place* is :func:`kept_in_place` of the call; the word is read from where the run was started.
    """

    cwd: str
    in_place: bool = True

    def search(self, word: str) -> bool:
        return CREDENTIAL_PLACE.search(word) is not None and not (self.in_place and is_tracked_file(word, self.cwd))


def _from_the_run(word: Path, cwd: str) -> Path:
    """*word* below the real directory of the run, so only a link inside the work tree tells against it."""
    real = Path(os.path.realpath(cwd))
    for start in (Path(cwd), real):
        if word.is_absolute() and word.is_relative_to(start):
            return real / word.relative_to(start)
    return real / word
