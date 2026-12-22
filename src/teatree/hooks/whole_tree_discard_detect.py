"""Refuse a git command that discards a whole working tree: ``git reset --hard`` or a ``git clean`` that deletes.

``reset --hard`` overwrites every tracked change and ``clean`` deletes every untracked file; no reflog
keeps either. Every ``git clean`` but a dry run (``-n`` / ``--dry-run``, read as git reads its options, an
unknown option refused) is refused, since config such as
``clean.requireForce=false`` makes one delete without ``-f``. Long options match by any prefix git accepts
(``--ha`` is ``--hard``). The command is lexed per segment, nested substitutions included, so the words
inside a quoted commit message or a grep pattern are not a call. The git program matches by its basename
(``/usr/bin/git``), and the text an inner shell, ``eval`` or ``git submodule foreach`` runs is read the same way. Given
an alias reader, a ``git <alias>`` is read as the expansion git would run (``-c alias.<name>=…`` first, then the
checkout's config, else the caller's), a command git itself runs never being an alias. A command that cannot be
lexed, or an alias that cannot be read, is refused, so a parse failure never lets one through; an alias in a
checkout the guard cannot find (a variable, a substitution) is refused only when the words after it could discard.
The grant carve-out keeps its own broader text match: there a false match only means a grant does not pass.
"""

import contextlib
import posixpath
import re
import shlex
from collections.abc import Callable
from itertools import dropwhile

from teatree.hooks._shell_lexer import ShellWordError, split_words
from teatree.hooks.forge_subcommand import basename, program_words
from teatree.hooks.gate_bypass_invocation import embedded_commands
from teatree.hooks.git_commands import GIT_COMMANDS
from teatree.hooks.git_invocation import GitParts, executed_argvs, git_parts

#: Reads ``alias.<name>`` for a git run in a directory (relative to the command's own, ``""`` for it): the
#: expansion, ``None`` when unset, or :class:`AliasUnreadable`.
type AliasReader = Callable[[str, str], str | None]


class AliasUnreadable(Exception):  # noqa: N818 — reads as the condition it reports, like ShellWordError
    """The git config that names an alias's expansion could not be read."""


class CheckoutUnresolved(AliasUnreadable):
    """The checkout a git command runs in cannot be found by the guard: a variable, a substitution, no such path."""


DENY_REASON = (
    "BLOCKED: `git reset --hard` and `git clean` discard uncommitted work that nothing can bring back. "
    "Commit the work first, or move the branch with `git reset --keep <ref>`, which refuses to overwrite "
    "local changes. To see what a clean would delete, run `git clean -n`."
)

_CLEAN_LONG_OPTIONS = (
    "--dry-run",
    "--no-dry-run",
    "--force",
    "--no-force",
    "--quiet",
    "--no-quiet",
    "--exclude",
)
_CLEAN_SHORT_FLAGS = frozenset("dfiqxX")
_UNLEXED_HINT = (
    "The guard cannot tell whether it runs `git reset --hard` or a `git clean` that deletes; fix the quoting."
)
_UNREAD_ALIAS_HINT = "The guard cannot tell what the alias runs; run its expansion directly."
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_SCRIPT_FLAG = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_INNER_DEPTH = 4


def whole_tree_discard_deny_reason(command: str, *, depth: int = 0, alias: AliasReader | None = None) -> str | None:
    try:
        segments = executed_argvs(command)
    except ShellWordError as exc:
        return f"BLOCKED: {exc.refusal}. {_UNLEXED_HINT}"
    for segment in segments:
        parts = git_parts(segment) or git_parts(program_words(segment))
        if parts is not None and (reason := _git_reason(parts, alias, depth)) is not None:
            return reason
        if depth < _INNER_DEPTH:
            for inner in _inner_commands(program_words(segment)):
                if (reason := whole_tree_discard_deny_reason(inner, depth=depth + 1, alias=alias)) is not None:
                    return reason
    return None


def _git_reason(parts: GitParts, alias: AliasReader | None, depth: int) -> str | None:
    options, subcommand, args = parts
    if _discards(subcommand, args):
        return DENY_REASON
    if alias is None or subcommand in GIT_COMMANDS or depth >= _INNER_DEPTH:
        return None
    try:
        expansion = _alias_expansion(options, subcommand, alias)
        if expansion and expansion.startswith("!"):
            script = " ".join([expansion[1:], shlex.join(args)])
            return whole_tree_discard_deny_reason(script, depth=depth + 1, alias=alias)
        expanded = git_parts(["git", *split_words(expansion), *args]) if expansion else None
    except (AliasUnreadable, ShellWordError) as exc:
        if isinstance(exc, CheckoutUnresolved) and not _could_discard(args):
            return None
        return f"BLOCKED: the git alias `{subcommand}` could not be read ({exc}). {_UNREAD_ALIAS_HINT}"
    return None if expanded is None else _git_reason(([*options, *expanded[0]], *expanded[1:]), alias, depth + 1)


def _alias_expansion(options: list[tuple[str, str]], subcommand: str, alias: AliasReader) -> str | None:
    key = f"alias.{subcommand.lower()}"
    for name, value in reversed(options):
        setting, _, expansion = value.partition("=")
        if name == "--config-env" and setting.lower() == key:
            msg = f"`{key}` is taken from the environment"
            raise AliasUnreadable(msg)
        if name == "-c" and setting.lower() == key:
            return expansion
    directory = posixpath.join("", *(value for name, value in options if name == "-C"))
    try:
        return alias(directory, subcommand)
    except CheckoutUnresolved:
        found = None
        if directory:
            with contextlib.suppress(AliasUnreadable):
                found = alias("", subcommand)
        if found is None:
            raise
        return found


def _could_discard(args: list[str]) -> bool:
    """Whether the words after an alias the guard cannot read could make it a hard reset or a forced clean."""
    return any(
        arg in {"reset", "clean"}
        or _long_option(arg, "--hard")
        or _long_option(arg, "--force")
        or (arg.startswith("-") and not arg.startswith("--") and "f" in arg)
        for arg in args
    )


def _inner_commands(words: list[str]) -> list[str]:
    if words and basename(words[0]) in _SHELLS:
        script_at = next((at for at, word in enumerate(words[1:-1], start=2) if _SCRIPT_FLAG.match(word)), None)
        return [words[script_at]] if script_at is not None else []
    return [*embedded_commands(words), *_foreach_scripts(git_parts(words))]


def _foreach_scripts(parts: GitParts | None) -> list[str]:
    """What ``git submodule foreach`` runs in each submodule: one word is a script, several are an argv."""
    if parts is None or parts[1] != "submodule" or "foreach" not in parts[2]:
        return []
    words = parts[2][parts[2].index("foreach") + 1 :]
    run = list(dropwhile(lambda word: word.startswith("-"), words))
    return [run[0] if len(run) == 1 else shlex.join(run)] if run else []


def _discards(subcommand: str, args: list[str]) -> bool:
    if subcommand == "reset":
        return any(_long_option(arg, "--hard") for arg in args)
    if subcommand == "clean":
        return not _clean_is_dry_run(args)
    return False


def _clean_is_dry_run(args: list[str]) -> bool:
    dry_run = False
    words = iter(args)
    for arg in words:
        if arg == "--":
            break
        if arg.startswith("--"):
            name = _clean_long_option(arg.split("=", 1)[0])
            if name is None:
                return False
            if name == "--exclude" and "=" not in arg:
                next(words, None)
            dry_run = {"--dry-run": True, "--no-dry-run": False}.get(name, dry_run)
        elif arg.startswith("-") and len(arg) > 1:
            flags, exclude, pattern = arg[1:].partition("e")
            if not set(flags) <= {"n", *_CLEAN_SHORT_FLAGS}:
                return False
            if exclude and not pattern:
                next(words, None)
            dry_run = dry_run or "n" in flags
    return dry_run


def _clean_long_option(prefix: str) -> str | None:
    if prefix in _CLEAN_LONG_OPTIONS:
        return prefix
    matches = [option for option in _CLEAN_LONG_OPTIONS if len(prefix) > len("--") and option.startswith(prefix)]
    return matches[0] if len(matches) == 1 else None


def _long_option(arg: str, option: str) -> bool:
    return len(arg) > len("--") and option.startswith(arg.split("=", 1)[0])
