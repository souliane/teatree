"""The cheap, effect-specific closers of the bypass gate: what a rename, a wrapper or a side door would hide.

Each check names one effect and nothing else: a command that removes or overrides the variables a write is
attributed by, a git alias or hooks path injected through the environment, a hook, settings or guard file removed or
overwritten, the control database fed SQL from a file or a pipe, a command handed to a scheduler or a terminal
multiplexer, a copy of ``t3`` under another name. ``python -c``, heredocs, aliases and wrappers in general stay
allowed, because headless coders use them. It is a heuristic: a script run from a file, or a spelling not listed
here, still passes.

Pure and stdlib-only, shared by Lane B and the cold PreToolUse subprocess through
:mod:`teatree.hooks.gate_bypass_detect`.
"""

import re
from collections.abc import Sequence
from typing import Final

from teatree.hooks.forge_subcommand import basename
from teatree.hooks.git_bypass_detect import HOOKS_PATH_NAME

ALIAS_DANGER: Final = re.compile(r"--force|--no-verify|--mirror|hooksPath|(?:^|\s)-f(?:\s|$)", re.IGNORECASE)
T3_LOOKUP: Final = re.compile(r"(?:^|/)t3$|\b(?:command -v|which|type -p)\s+t3\b")

_IDENTITY_NAMES: Final = r"(?:[A-Z0-9_]*SESSION_ID|T3_LOOP_RUNNER_SESSION|T3_LOOP_RUNNER_PID)"
_IDENTITY_CHANGE: Final = re.compile(
    rf"(?<![\w$.\[\]'\"]){_IDENTITY_NAMES}=(?!\$)|(?:\bunset\b|\s-u\b|\s--unset\b)[\s=][^;&|\n]*?\b{_IDENTITY_NAMES}\b"
)
_GIT_ENV_KEY: Final = re.compile(r"\bGIT_CONFIG_KEY_(\d+)=(\S+)")
_GIT_ENV_VALUE: Final = re.compile(r"""\bGIT_CONFIG_VALUE_(\d+)=('[^']*'|"[^"]*"|\S+)""")
_PROTECTED_FILE: Final = re.compile(
    r"(?:^|/)\.[a-z0-9_-]+/(?:hooks|plugins)/|(?:^|/)hooks/factory-hooks\.json$"
    r"|(?:^|/)\.[a-z0-9_-]+/settings(?:\.local)?\.json$|(?:^|/)hooks/scripts/gate_bypass_guard\.py$"
)
_DESTRUCTIVE: Final = frozenset({"rm", "mv", "chmod", "chown", "chattr", "truncate", "shred", "unlink", "rmdir"})
_DESTINATION: Final = frozenset({"cp", "install", "rsync", "ln", "dd"})
_IN_PLACE: Final = frozenset({"sed", "perl"})
_REDIRECT_TARGET: Final = re.compile(r"""(?<![\w&>-])\d*>>?\s*['"]?([^\s'"|;&<>]+)""")
_SQL_FEED: Final = re.compile(r"\|\s*(?:\S+/)?(?:sqlite3|psql)\b|\b(?:sqlite3|psql)\b[^|;&\n]*<(?!<)")
_CONTROL_DB: Final = re.compile(r"teatree|(?:^|/)db\.sqlite3$|FACTORY_CONTROL_DB_URL")
_SQL_CLIS: Final = frozenset({"sqlite3", "psql"})
_SCHEDULERS: Final = frozenset({"at", "batch", "crontab"})
_FEEDERS: Final = frozenset({"echo", "printf"})
_HERESTRING: Final = re.compile(r"""<<<\s*(?:'([^']*)'|"([^"]*)"|(\S+))""")
_CRON_FIELDS: Final = re.compile(r"^\s*(?:@\w+\s+|(?:[\d*/,\-]+\s+){5})")
_EXTRA_WRAPPERS: Final = frozenset(
    {"ionice", "taskset", "chrt", "cpulimit", "unbuffer", "doas", "pkexec", "systemd-run", "setpriv"}
)
_WRAPPER_OPERAND: Final = re.compile(r"^[\d,x:\-]+$", re.IGNORECASE)


def identity_change_reason(command: str) -> str | None:
    """Why a command that removes or overrides the variables a write is attributed by is refused, or ``None``."""
    if _IDENTITY_CHANGE.search(command):
        return "removing or overriding the session identity variables hides who a write is attributed to"
    return None


def git_env_reason(command: str) -> str | None:
    """A git alias that expands to a force push or a hooks path, injected through ``GIT_CONFIG_*`` variables."""
    values = {index: value.strip("'\"") for index, value in _GIT_ENV_VALUE.findall(command)}
    for index, key in _GIT_ENV_KEY.findall(command):
        name, value = key.lower(), values.get(index, "")
        if (name.startswith("alias.") and ALIAS_DANGER.search(value)) or name == f"core.{HOOKS_PATH_NAME}":
            return "a git alias or hooks path injected through GIT_CONFIG_* variables expands to a bypass"
    return None


def protected_file_reason(words: Sequence[str], command: str) -> str | None:
    """A hook, settings or guard file removed, moved, edited in place, overwritten or copied over."""
    if words:
        program, args = basename(words[0]), [word for word in words[1:] if not word.startswith("-")]
        if _touches_protected(program, words, args):
            return "removing or overwriting a hook, settings or guard file switches the gate off without naming it"
    if any(_PROTECTED_FILE.search(target) for target in _REDIRECT_TARGET.findall(command)):
        return "redirecting output over a hook, settings or guard file switches the gate off without naming it"
    return None


def _touches_protected(program: str, words: Sequence[str], args: Sequence[str]) -> bool:
    if program in _DESTRUCTIVE or program == "tee":
        return any(_PROTECTED_FILE.search(arg) for arg in args)
    if program in _DESTINATION:
        return bool(args) and _PROTECTED_FILE.search(args[-1]) is not None
    if program in _IN_PLACE and any(re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z.]*", word) for word in words[1:]):
        return any(_PROTECTED_FILE.search(arg) for arg in args)
    return False


def sql_feed_reason(segments: Sequence[Sequence[str]], command: str) -> str | None:
    """The control database fed SQL the command line does not show: from a file, or from a pipe."""
    if not _SQL_FEED.search(command):
        return None
    for words in segments:
        if basename(words[0]) not in _SQL_CLIS or "-readonly" in words:
            continue
        args = _operands(words[1:])
        if len(args) == 1 and _CONTROL_DB.search(args[0]):
            return "SQL fed from a file or a pipe to the control database cannot be checked for what it writes"
    return None


def _operands(words: Sequence[str]) -> list[str]:
    """The words that are neither options nor part of a redirection."""
    operands: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word[:1] in {"<", ">"}:
            skip = word in {"<", ">", ">>"}
        elif not word.startswith("-"):
            operands.append(word)
    return operands


def scheduled_commands(segments: Sequence[Sequence[str]], command: str) -> list[str]:
    """Command lines handed to ``at``, ``batch`` or ``crontab`` through ``echo``, ``printf`` or a here-string."""
    programs = {basename(words[0]) for words in segments}
    if not programs & _SCHEDULERS:
        return []
    texts = [" ".join(words[1:]) for words in segments if basename(words[0]) in _FEEDERS]
    texts += [next(part for part in match if part) for match in _HERESTRING.findall(command)]
    return [_CRON_FIELDS.sub("", text) for text in texts]


def copy_of_t3_reason(program: str, args: Sequence[str]) -> str | None:
    """A copy or install of ``t3`` under another name hides the program word every other check looks for."""
    if program in {"cp", "install"} and any(T3_LOOKUP.search(word) for word in args if not word.startswith("-")):
        return "a copy of `t3` under another name renames the program every gate check looks for"
    return None


def peel_wrappers(words: Sequence[str]) -> list[str]:
    """The program words after the scheduling and privilege wrappers (``ionice -c3``, ``taskset 1``, ``chrt -f 10``)."""
    index = 0
    while index < len(words) and basename(words[index]) in _EXTRA_WRAPPERS:
        index += 1
        while index < len(words) and (words[index].startswith("-") or _WRAPPER_OPERAND.match(words[index])):
            index += 1
    return list(words[index:]) or list(words)
