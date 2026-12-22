"""The git subcommands the privileged git runs: a closed list, and for four of them the forms that run no program."""

from collections.abc import Sequence
from typing import Final

ALLOWED_SUBCOMMANDS: Final = frozenset(
    {
        "add",
        "apply",
        "archive",
        "bisect",
        "blame",
        "branch",
        "cat-file",
        "check-attr",
        "check-ignore",
        "checkout",
        "checkout-index",
        "cherry",
        "cherry-pick",
        "clean",
        "clone",
        "commit",
        "commit-tree",
        "config",
        "count-objects",
        "credential",
        "describe",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "fetch",
        "for-each-ref",
        "grep",
        "hash-object",
        "init",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge",
        "merge-base",
        "merge-tree",
        "mktree",
        "mv",
        "name-rev",
        "patch-id",
        "pull",
        "push",
        "read-tree",
        "rebase",
        "reflog",
        "remote",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "revert",
        "rm",
        "shortlog",
        "show",
        "show-ref",
        "stash",
        "status",
        "submodule",
        "switch",
        "symbolic-ref",
        "tag",
        "update-index",
        "update-ref",
        "var",
        "version",
        "worktree",
        "write-tree",
    }
)
ALLOWED_BISECT: Final = frozenset({"start", "bad", "good", "new", "old", "terms", "skip", "reset", "log", "replay"})
ALLOWED_SUBMODULE: Final = frozenset(
    {"add", "status", "init", "deinit", "update", "set-branch", "set-url", "summary", "sync", "absorbgitdirs"}
)
NESTED: Final = {"bisect": ALLOWED_BISECT, "submodule": ALLOWED_SUBMODULE}
PROGRAM_LETTER: Final = {"rebase": "x", "grep": "O"}


def _first_word(arguments: Sequence[str]) -> str:
    return next((word for word in arguments if not word.startswith("-")), "")


def _program_letter(subcommand: str, arguments: Sequence[str]) -> str:
    letter = PROGRAM_LETTER.get(subcommand, "")
    for word in arguments:
        if word == "--":
            break
        if letter and word.startswith("-") and not word.startswith("--") and letter in word[1:]:
            return f"{word} names a program for git to run, which the guard does not let a caller choose"
    return ""


def refusal(subcommand: str, arguments: Sequence[str]) -> str:
    if subcommand not in ALLOWED_SUBCOMMANDS:
        return f"git {subcommand} is not a command the guard lets a role run"
    if allowed := NESTED.get(subcommand):
        nested = _first_word(arguments)
        if nested and nested not in allowed:
            return f"git {subcommand} {nested} runs a program, which the guard does not let a caller choose"
    return _program_letter(subcommand, arguments)
