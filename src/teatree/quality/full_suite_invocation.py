"""Does a command text run pytest across the whole ``testpaths`` tree?

Extracted from ``tests/test_no_full_suite_on_pre_push.py`` so
the push-hook guard and the per-phase local-verification guard
(:mod:`teatree.quality.local_verification`) share ONE matcher instead of two copies
that drift apart — the trailing-slash blind spot the push guard closed would
otherwise have to be closed twice.

The shell reader preserves quoted arguments and command boundaries. An unreadable command is refused.

The roots are passed in rather than discovered: ``testpaths`` lives in ``pyproject.toml``
and deriving it there keeps this module a pure stdlib leaf with no repo-root guessing.
"""

import re
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

from teatree.hooks._shell_lexer import ShellWordError, split_commands, tokenize

#: pytest/xdist options that never consume the next token, so a path following one is a
#: genuine collection target rather than a value. Every other option is assumed to take a
#: value: a plugin's options cannot be enumerated here, and over-consuming reports an
#: unscoped run while under-consuming hides one.
FLAG_OPTIONS: frozenset[str] = frozenset(
    {
        "--quiet",
        "--verbose",
        "--version",
        "--exitfirst",
        "--failed-first",
        "--last-failed",
        "--lf",
        "--ff",
        "--nf",
        "--new-first",
        "--no-header",
        "--showlocals",
        "--no-showlocals",
        "--no-summary",
        "--force-short-summary",
        "--no-fold-skipped",
        "--disable-pytest-warnings",
        "--disable-warnings",
        "--disable-plugin-autoload",
        "--strict",
        "--strict-config",
        "--strict-markers",
        "--setup-show",
        "--setup-plan",
        "--setup-only",
        "--setupshow",
        "--setupplan",
        "--setuponly",
        "--trace-config",
        "--traceconfig",
        "--cache-clear",
        "--runxfail",
        "--xfail-tb",
        "--continue-on-collection-errors",
        "--keep-duplicates",
        "--keepduplicates",
        "--collect-only",
        "--collectonly",
        "--co",
        "--collect-in-virtualenv",
        "--noconftest",
        "--pyargs",
        "--lsof",
        "--full-trace",
        "--fulltrace",
        "--pdb",
        "--trace",
        "--fixtures",
        "--fixtures-per-test",
        "--funcargs",
        "--markers",
        "--stepwise",
        "--stepwise-reset",
        "--stepwise-skip",
        "--sw",
        "--sw-reset",
        "--sw-skip",
        "--doctest-modules",
        "--doctest-ignore-import-errors",
        "--doctest-continue-on-failure",
        "--reuse-db",
        "--create-db",
        "--no-migrations",
        "--nomigrations",
        "--migrations",
        "--fail-on-template-vars",
        "--loadscope-reorder",
        "--no-loadscope-reorder",
        "--looponfail",
        "--cov-append",
        "--cov-branch",
        "--cov-reset",
        "--no-cov",
        "--no-cov-on-fail",
    }
)

_SHORT_FLAGS = "qxvslVf"
_SHORT_VALUES = "nkmopWcr"
WORKERS_FLAGS = ("-n", "--numprocesses")
_VALUE_OPTIONS = {
    *WORKERS_FLAGS,
    *(f"-{letter}" for letter in _SHORT_VALUES),
    "--ignore",
    "--ignore-glob",
    "--deselect",
    "--basetemp",
    "--rootdir",
    "--confcutdir",
    "--junitxml",
    "--junit-xml",
    "--log-file",
    "--cov",
    "--cov-config",
    "--cov-report",
}


def declared_testpaths(pyproject: Path) -> tuple[str, ...]:
    """The declared ``testpaths`` from *pyproject*.

    Deriving the forbidden root from the config means a directory rename moves the root
    with it, instead of silently un-guarding the old name.
    """
    ini = tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]
    return tuple(ini["testpaths"])


def pytest_argvs(text: str) -> list[list[str]]:
    words = ([token.value for token in segment] for segment in split_commands(tokenize(text)))
    return [argv[argv.index("pytest") + 1 :] for argv in words if "pytest" in argv]


def short_option(word: str) -> str:
    """Drop grouped flags before an option with a value, e.g. -qn2, without scanning inside -kname."""
    return re.sub(rf"^-[^-{_SHORT_VALUES}d]+(?=[{_SHORT_VALUES}d])", "-", word)


def worker_count(pytest_args: Sequence[str]) -> int | None:
    """How many xdist workers the run asks for; 0 without ``-n``, ``None`` for a count only xdist knows (``auto``)."""
    asked = "0"
    for index, word in enumerate(pytest_args):
        argument = short_option(word)
        if argument in WORKERS_FLAGS:
            asked = pytest_args[index + 1] if index + 1 < len(pytest_args) else ""
        elif argument.startswith("--numprocesses="):
            asked = argument.partition("=")[2]
        elif argument.startswith("-n"):
            asked = argument[2:].removeprefix("=")
    return int(asked) if asked.isdecimal() else None


def positional_args(argv: Sequence[str], *, on_ambiguous: Callable[[str], None] | None = None) -> list[str]:
    """The positional (non-option, non-option-value) tokens of a pytest *argv*.

    An unfamiliar option is assumed to consume the next token — a plugin
    adds options this stdlib leaf cannot enumerate. Reading such a value as a collection
    target is what let ``pytest --basetemp /tmp/pt`` present as scoped while it collected
    the whole tree, so the ambiguous token is dropped and the invocation reads as unscoped.
    """
    positionals: list[str] = []
    pending = ""
    words = iter(argv)
    for word in words:
        tok = short_option(word)
        if pending and not tok.startswith("-"):
            if on_ambiguous and pending not in _VALUE_OPTIONS:
                on_ambiguous(tok)
            pending = ""
            continue
        if tok == "--":
            positionals.extend(words)
            break
        if tok.startswith("-"):
            flag = re.fullmatch(rf"-(?:[{_SHORT_VALUES}].+|[{_SHORT_FLAGS}]+)", tok)
            pending = "" if "=" in tok or tok in FLAG_OPTIONS or flag else tok
            continue
        positionals.append(tok)
    return positionals


def _is_testpaths_root(arg: str, roots: tuple[str, ...]) -> bool:
    candidate = PurePosixPath(arg)
    return any(candidate == PurePosixPath(root) for root in roots)


def runs_full_suite(command_text: str, roots: tuple[str, ...]) -> bool:
    """Whether *command_text* runs pytest across the whole *roots* tree.

    True for a bare ``pytest`` (no positional path) or one whose positional path
    normalises to a *roots* entry (``tests``, ``tests/``, ``./tests/``, quoted).
    A scoped path (``tests/quality``, ``tests/foo.py::T``) returns False.  # skill-symbol-ref: illustrative selector
    """
    try:
        argvs = pytest_argvs(command_text)
    except ShellWordError:
        return True
    for argv in argvs:
        positionals = positional_args(argv)
        if not positionals or any(_is_testpaths_root(p, roots) for p in positionals):
            return True
    return False
