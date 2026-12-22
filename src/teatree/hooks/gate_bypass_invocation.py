"""Which part of a command line is a teatree CLI call, whatever wraps it.

The bypass gate must see ``t3 teatree config_setting set …`` the same way when an agent writes it as
``python -m teatree …``, ``uv run t3 …``, ``python manage.py …``, ``docker compose exec worker t3 …`` or
``ssh box 't3 …'``. This leaf peels those wrappers (the env/sudo/nohup family is already peeled by
:func:`teatree.hooks.forge_subcommand.program_words`) and returns the argument list that follows the teatree entry
point, so the detector reads arguments structurally instead of matching one spelling.

Pure and stdlib-only, so Lane B and the cold PreToolUse subprocess share it.
"""

import re
from collections.abc import Sequence
from typing import Final

from teatree.hooks.forge_subcommand import basename

_ENTRY_POINTS: Final = frozenset({"t3", "teatree", "django-admin"})
_PYTHON: Final = re.compile(r"^python[\d.]*$")
_MODULE_ENTRY_POINTS: Final = frozenset({"teatree", "t3", "django"})
_RUNNERS: Final = frozenset(
    {
        "uv",
        "uvx",
        "pipx",
        "poetry",
        "pdm",
        "hatch",
        "tox",
        "docker",
        "podman",
        "kubectl",
        "ssh",
        "su",
        "runuser",
        "watch",
        "flock",
        "parallel",
        "script",
        "chroot",
        "nsenter",
        "setpriv",
        "unshare",
        "tmux",
        "screen",
        "dtach",
    }
)
_MAX_SPAN: Final = 32
_MIN_FLAG_LENGTH: Final = 2
_INLINE_FLAGS: Final = {"python": "c", "perl": "eE", "ruby": "e", "node": "e", "nodejs": "e", "php": "r", "lua": "e"}


def teatree_arguments(words: Sequence[str]) -> list[list[str]]:
    """The argument list after every teatree entry point that the program *words* run (empty when none)."""
    if not words:
        return []
    if basename(words[0]) in _RUNNERS:
        return [args for index in range(1, min(len(words), _MAX_SPAN)) for args in _entry(words[index:])]
    return _entry(words)


def embedded_commands(words: Sequence[str]) -> list[str]:
    """Command lines the program *words* pass on as text: ``eval``'s operands, a runner's quoted remote command."""
    if not words:
        return []
    program = basename(words[0])
    if program == "eval":
        return [" ".join(words[1:])]
    if program in _RUNNERS:
        return [word for word in words[1:] if " " in word.strip()]
    return []


def runs_python(words: Sequence[str]) -> bool:
    return bool(words) and _PYTHON.match(basename(words[0])) is not None


def inline_code(words: Sequence[str]) -> list[str]:
    """The code an interpreter is handed on its command line (``python -c``, ``perl -e``, ``node -e``, ``ruby -e``)."""
    if not words:
        return []
    program = basename(words[0])
    flags = _INLINE_FLAGS.get("python" if _PYTHON.match(program) else program)
    if flags is None:
        return []
    return [words[index + 1] for index, word in enumerate(words[:-1]) if _is_inline_flag(word, flags)]


def _is_inline_flag(word: str, flags: str) -> bool:
    return len(word) >= _MIN_FLAG_LENGTH and word[0] == "-" and word[1] != "-" and word[-1] in flags


def _entry(words: Sequence[str]) -> list[list[str]]:
    program = basename(words[0])
    if program in _ENTRY_POINTS:
        return [list(words[1:])]
    if _PYTHON.match(program):
        return _python_entry(words[1:])
    return []


def _python_entry(args: Sequence[str]) -> list[list[str]]:
    for index, word in enumerate(args):
        if word == "-m" and index + 1 < len(args) and basename(args[index + 1]) in _MODULE_ENTRY_POINTS:
            return [list(args[index + 2 :])]
        if basename(word) == "manage.py":
            return [list(args[index + 1 :])]
    return []
