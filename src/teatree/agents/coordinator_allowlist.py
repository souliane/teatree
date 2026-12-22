"""The coordinator's shell is default-deny: only these programs, with these arguments, run.

The strict reader (`coordinator_shell`) leaves simple commands made of literal words. A simple command runs only
when its program is on this list and its arguments pass the program's rules; every path argument is checked
against the protected places. Everything else, however harmless it looks, is refused and the model is told to
ask the owner for exactly that command.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise

from teatree.agents import coordinator_allowlist_git as git_rules
from teatree.agents import coordinator_allowlist_programs as programs
from teatree.agents.coordinator_path_rules import PathChecker
from teatree.agents.coordinator_shell import Simple

PathCheck = PathChecker
_BIN = re.compile(r"^(/usr)?/bin/([A-Za-z0-9._-]+)$")
_CD = "cd"


@dataclass(frozen=True, slots=True)
class Reader:
    """A read-only program: flags that would write or run something are refused, the rest are paths or text."""

    deny: frozenset[str] = frozenset()
    pattern_args: int = 0
    pattern_unless: frozenset[str] = frozenset()
    text_only: bool = False
    max_positionals: int | None = None
    abbrev: bool = True
    walks: bool = False
    walk_flags: frozenset[str] = frozenset()
    link_flags: frozenset[str] = frozenset()
    dirs_walk: bool = False


def _deny(*flags: str) -> frozenset[str]:
    return frozenset(flags)


_SEARCH_PATTERN = _deny("-e", "-f", "--regexp", "--file")
#: What starts a walk of the tree below a path, and what makes the walk follow links (refused).
_GREP_WALK = _deny("-r", "-R", "--recursive", "--dereference-recursive", "--directories=recurse", "recurse")
_GREP_LINKS = _deny("-R", "--dereference-recursive")
_READERS: dict[str, Reader] = {
    **dict.fromkeys(("cat", "head", "cut", "column", "rev", "tac", "nl", "realpath", "readlink", "stat"), Reader()),
    **dict.fromkeys(("cmp", "df"), Reader()),
    "ls": Reader(walk_flags=_deny("-R", "--recursive"), link_flags=_deny("-L", "--dereference")),
    "diff": Reader(walk_flags=_deny("-r", "--recursive"), dirs_walk=True),
    "du": Reader(walks=True, link_flags=_deny("-L", "--dereference")),
    **dict.fromkeys(
        ("echo", "printf", "true", "false", "sleep", "seq", "basename", "dirname", "which", "pwd"),
        Reader(text_only=True),
    ),
    **dict.fromkeys(("whoami", "id", "uname"), Reader(text_only=True)),
    "hostname": Reader(max_positionals=0),
    "uptime": Reader(text_only=True),
    "journalctl": Reader(
        deny=_deny("-f", "--follow", "--vacuum-size", "--vacuum-time", "--vacuum-files", "--rotate", "--flush")
        | _deny("--sync", "-D", "--directory", "--file", "--root", "--setup-keys"),
        text_only=True,
    ),
    "tail": Reader(deny=_deny("-f", "-F", "--follow", "--retry")),
    "wc": Reader(deny=_deny("--files0-from")),
    "sort": Reader(deny=_deny("-o", "--output", "--compress-program", "-T", "--temporary-directory")),
    "uniq": Reader(max_positionals=1),
    "tr": Reader(pattern_args=2),
    "file": Reader(deny=_deny("-C", "--compile", "-m", "--magic-file")),
    "date": Reader(deny=_deny("-s", "--set"), text_only=True),
    "tree": Reader(deny=_deny("-o"), walks=True, link_flags=_deny("-l")),
    "jq": Reader(
        deny=_deny("-f", "--from-file", "--rawfile", "--slurpfile", "--args", "--jsonargs", "-L"),
        pattern_args=1,
        abbrev=False,
    ),
    **dict.fromkeys(
        ("grep", "egrep", "fgrep"),
        Reader(pattern_args=1, pattern_unless=_SEARCH_PATTERN, walk_flags=_GREP_WALK, link_flags=_GREP_LINKS),
    ),
    "rg": Reader(
        deny=_deny("--pre", "--pre-glob", "--hostname-bin", "-z", "--search-zip"),
        pattern_args=1,
        pattern_unless=_SEARCH_PATTERN | _deny("--files"),
        abbrev=False,
        walks=True,
        link_flags=_deny("-L", "--follow"),
    ),
}
_SPECIAL: dict[str, Callable[[tuple[str, ...], PathCheck], str | None]] = {
    "git": git_rules.git,
    "gh": programs.gh,
    "docker": programs.docker,
    "t3": programs.t3,
    "find": programs.find,
    "sed": programs.sed,
    "ps": programs.ps,
    "printenv": programs.printenv,
}


def _flag_value_paths(args: tuple[str, ...], check: PathCheck) -> str | None:
    """A `--flag=/path` value is a path like any other word."""
    values = (arg.partition("=")[2] for arg in args if arg.startswith("--") and "=" in arg)
    return next(
        (reason for value in values if ("/" in value or value.startswith("~")) and (reason := check(value))), None
    )


def _summary_only(args: tuple[str, ...]) -> bool:
    """Whether `du` prints one total per argument and so lists nothing below it."""
    depth_zero = any(a in {"--max-depth=0", "-d0"} for a in args) or any(
        (a, b) in {("-d", "0"), ("--max-depth", "0")} for a, b in pairwise(args)
    )
    return depth_zero or any(programs.has_flag(a, "-s") or a == "--summarize" for a in args)


def _walks(reader: Reader, args: tuple[str, ...], targets: list[str], check: PathCheck) -> bool:
    flagged = any(
        programs.has_flag(a, f, abbrev=reader.abbrev) if f.startswith("-") else a == f
        for a in args
        for f in reader.walk_flags
    )
    if reader.walks or flagged:
        return True
    return reader.dirs_walk and any(check.is_dir(target) for target in targets)


def _walk_reason(
    program: str, reader: Reader, args: tuple[str, ...], targets: list[str], check: PathCheck
) -> str | None:
    if not _walks(reader, args, targets, check) or (program == "du" and _summary_only(args)):
        return None
    if any(programs.has_flag(a, f, abbrev=reader.abbrev) for a in args for f in reader.link_flags):
        return "a recursive read may not follow links"
    return next((reason for target in targets or ["."] if (reason := check.root(target))), None)


def _read(program: str, reader: Reader, args: tuple[str, ...], check: PathCheck) -> str | None:
    if any(programs.has_flag(a, f, abbrev=reader.abbrev) for a in args for f in reader.deny):
        return "a flag that writes a file or runs a program is not allowed"
    words = [a for a in args if not a.startswith("-")]
    if reader.max_positionals is not None and len(words) > reader.max_positionals:
        return "that form can write a file"
    if reader.text_only:
        return None
    named = any(programs.has_flag(a, f, abbrev=reader.abbrev) for a in args for f in reader.pattern_unless)
    skip = 0 if named else reader.pattern_args
    targets = words[skip:]
    reason = next((found for word in targets if (found := check(word))), None) or _flag_value_paths(args, check)
    return reason or _walk_reason(program, reader, args, targets, check)


def program_of(word: str) -> str | None:
    """The bare program name, or ``None`` for a program run by path outside the system bin directories."""
    if "/" not in word:
        return word
    found = _BIN.match(word)
    return found.group(2) if found else None


def denied_reason(argv: Simple, check: PathCheck) -> str | None:
    """Why *argv* may not run, else ``None``."""
    program = program_of(argv[0])
    if program is None:
        return "it runs a program by its path"
    args = argv[1:]
    if program == _CD:
        return "cd takes one directory" if len(args) > 1 else next((r for a in args if (r := check(a))), None)
    if program in _SPECIAL:
        return _SPECIAL[program](args, check)
    reader = _READERS.get(program)
    if reader is None:
        return f"`{program}` is not on the coordinator's allowlist"
    return _read(program, reader, args, check)
