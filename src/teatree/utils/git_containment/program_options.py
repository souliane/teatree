"""The options of a git verb that run a program they name or write a file they name, which no factory git is given."""

from collections.abc import Mapping, Sequence
from typing import Final

from teatree.utils.git_containment.argv import END_OF_OPTIONS, is_git, verb_index

#: The long options that name a program git then runs.
PROGRAM_OPTIONS: Final = ("--receive-pack", "--upload-pack", "--exec", "--extcmd", "--open-files-in-pager")
_OUTPUT_FILE: Final = "--output"
_DIFF_VERBS: Final = frozenset({"diff", "format-patch", "log", "reflog", "show", "stash", "whatchanged"})
_RECEIVING_VERBS: Final = frozenset({"clone", "fetch", "fetch-pack", "ls-remote", "pull"})
_SENDING_VERBS: Final = frozenset({"push", "send-pack"})
#: What no factory git asks of a verb: the options that run a program they name, or write a file they name.
_NEVER_GIVEN: Final[Mapping[str, tuple[str, ...]]] = {
    **dict.fromkeys(_RECEIVING_VERBS, ("--upload-pack", "--exec")),
    **dict.fromkeys(_SENDING_VERBS, ("--receive-pack", "--exec")),
    **dict.fromkeys(_DIFF_VERBS, (_OUTPUT_FILE,)),
    "archive": ("--exec",),
    "difftool": ("--extcmd",),
    "grep": ("--open-files-in-pager",),
    "rebase": ("--exec",),
}
_NEVER_GIVEN_SHORT: Final[Mapping[str, str]] = {"clone": "-u", "difftool": "-x", "grep": "-O", "rebase": "-x"}


def program_word(cmd: Sequence[str]) -> str | None:
    """The first word of a git *cmd* that git reads as naming a program to run or a file to write, else ``None``.

    A long option counts by any prefix of it, as git reads one. No factory command gives one, so such a word is a
    value (a remote, a ref, a path) that git would take for an option.
    """
    index = verb_index(cmd) if is_git(cmd) else None
    if index is None or (never := _NEVER_GIVEN.get(cmd[index])) is None:
        return None
    short = _NEVER_GIVEN_SHORT.get(cmd[index])
    rest = list(cmd[index + 1 :])
    words = rest[: rest.index(END_OF_OPTIONS)] if END_OF_OPTIONS in rest else rest
    for word in words:
        name = word.partition("=")[0]
        if len(name) > len(END_OF_OPTIONS) and any(option.startswith(name) for option in never):
            return word
        if short is not None and word.startswith(short) and not word.startswith("--"):
            return word
    return None
