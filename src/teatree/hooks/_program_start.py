"""Where a command segment's executed program starts, past its prefix words and wrappers.

The one reading every publish, leak and forge-subcommand detector applies to a segment's
leading words, so a call is the same call to all of them however it is wrapped. Stdlib-only
apart from the parser-primitives leaf, so Lane B and the cold PreToolUse subprocess share it.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from teatree.hooks._parser_primitives import _ENV_ASSIGNMENT_RE, canonical_leader

# The options ``uv run`` reads a value for, before the command it runs.
UV_RUN_VALUE_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        *("--with", "--with-editable", "--with-requirements", "--directory", "--project", "--python", "-p"),
        *("--package", "--group", "--only-group", "--no-group", "--extra", "--no-extra", "--env-file", "--index"),
        *("--default-index", "--index-url", "--extra-index-url", "--find-links", "-f", "--config-file", "--cache-dir"),
        *("--color", "--resolution", "--prerelease", "--link-mode", "--exclude-newer", "--refresh-package"),
        *("--reinstall-package", "--python-preference"),
    }
)

# Programs that run the command after their own options and operands (``timeout 60 gh``,
# ``sudo -u bot t3``, ``env -i gh``, ``uv run t3``), each mapped to the options that take the
# NEXT word as their value. Every leak and publish detector reads a segment past them.
WRAPPER_VALUE_OPTIONS: Final[Mapping[str, frozenset[str]]] = {
    "command": frozenset(),
    "nohup": frozenset(),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "exec": frozenset({"-a"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "xargs": frozenset(
        {"-n", "-L", "-I", "-J", "-R", "-P", "-s", "-d", "-E", "-a", "--max-args", "--max-procs", "--delimiter"}
    ),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "setsid": frozenset(),
    "sudo": frozenset(
        {
            *("-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-D", "--chdir", "-C"),
            *("--close-from", "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-U", "--other-user"),
            *("-R", "--chroot"),
        }
    ),
    "uv": UV_RUN_VALUE_OPTIONS,
}

# A wrapper named by two words: ``uv`` runs a command only as ``uv run``.
_WRAPPER_SUBCOMMANDS: Final[Mapping[str, str]] = {"uv": "run"}

# Wrappers whose own operands come before the program (``timeout DURATION gh …``): how many.
_WRAPPER_OPERANDS: Final[Mapping[str, int]] = {"timeout": 1}

# ``env -S STRING``: the wrapper runs the command STRING splits into, ahead of the words after it.
_SPLIT_STRING_OPTIONS: Final[frozenset[str]] = frozenset({"-S", "--split-string"})

# Words that open a compound command with a head of their own: ``case WORD in``, ``function NAME``, ``coproc``.
_COMPOUND_HEADS: Final[frozenset[str]] = frozenset({"case", "function", "coproc"})

# Bash compound-command reserved words and the brace-group opener that can LEAD a
# command segment without being the executed program: the body of an
# ``if``/``for``/``while``/``until``/``case`` compound command, and a
# ``{ …; }`` brace group, put the real publish verb one or more tokens in
# (``then gh …``, ``do gh …``, ``{ gh …``). Stripping them as leading tokens lets
# the leader-keyed publish/leak detectors see the ``gh``/``glab`` the wrapper
# hides. Stripping can only REVEAL a deeper leader, never hide one, and the
# leader-keyed catalogue still requires a forge leader — so a read command in a
# loop body (``do grep "gh pr create"``) canonicalises to ``grep`` and stays a
# non-publish. A bare ``(`` subshell opener needs no entry here: the shell lexer
# emits it as a command separator, so the subshell body is already its own
# segment leading with the forge tool; a ``(``, ``)`` or ``}`` read as a word is skipped.
_STRUCTURAL_LEADERS: Final[frozenset[str]] = frozenset(
    {"if", "then", "else", "elif", "fi", "while", "until", "for", "do", "done", "esac", "in", "!", "{", "}", "(", ")"}
)


@dataclass(frozen=True, slots=True)
class ProgramStart:
    """Where a segment's executed program word sits, and the ``env -S`` string its wrappers run instead."""

    index: int
    split_string: str | None = None


def program_start(words: Sequence[str]) -> ProgramStart:
    """Find the executed program past env assignments, navigation, compound words and every wrapper.

    The one reading of a segment's leading words that the publish, leak and forge-subcommand
    detectors share: a ``NAME=val`` run (:data:`_ENV_ASSIGNMENT_RE`), a ``cd``/``pushd`` pair,
    the compound-command words (:data:`_STRUCTURAL_LEADERS`, a ``case WORD in`` /
    ``function NAME`` / ``coproc`` head, a ``PATTERN)`` arm), and each wrapper of
    :data:`WRAPPER_VALUE_OPTIONS` with its options, their values and its operands. An
    ``env -S STRING`` stops the walk with the string its wrapper runs.
    """
    index = 0
    while index < len(words):
        word = words[index]
        if word in _COMPOUND_HEADS:
            index = _past_head(words, index)
            continue
        if _ENV_ASSIGNMENT_RE.fullmatch(word) or word in _STRUCTURAL_LEADERS or word.endswith(")"):
            index += 1
            continue
        if word in {"cd", "pushd"} and index + 1 < len(words):
            index += 2
            continue
        name = canonical_leader(word)
        value_options = WRAPPER_VALUE_OPTIONS.get(name)
        subcommand = _WRAPPER_SUBCOMMANDS.get(name)
        if value_options is None or (subcommand is not None and words[index + 1 : index + 2] != [subcommand]):
            break
        index, split_string = _past_wrapper_options(words, index + (2 if subcommand else 1), value_options)
        if split_string is not None:
            return ProgramStart(index, split_string)
        index += _WRAPPER_OPERANDS.get(name, 0)
    return ProgramStart(index)


def _past_head(words: Sequence[str], index: int) -> int:
    """The index past ``case WORD in``, ``function NAME`` or ``coproc`` (and its ``NAME`` before a ``{``)."""
    if words[index] == "function":
        return index + 2
    if words[index] == "coproc":
        return index + (2 if words[index + 2 : index + 3] == ["{"] else 1)
    return words.index("in", index) + 1 if "in" in words[index:] else len(words)


def _past_wrapper_options(words: Sequence[str], index: int, value_options: frozenset[str]) -> tuple[int, str | None]:
    """The index after a wrapper's options (``--`` ends them), and any ``env -S`` string they carry."""
    split_string: str | None = None
    while index < len(words) and words[index].startswith("-") and len(words[index]) > 1:
        name, glued = split_option(words[index])
        if name in _SPLIT_STRING_OPTIONS:
            split_string = glued if glued is not None else (words[index + 1] if index + 1 < len(words) else "")
        index += 2 if glued is None and name in value_options else 1
        if name == "--":
            break
    return index, split_string


def split_option(word: str) -> tuple[str | None, str | None]:
    """``(name, glued value)`` for an option word — ``-XPOST``, ``-ftitle=x``, ``--method=PUT``."""
    if word.startswith("--") and word != "--":
        name, sep, value = word.partition("=")
        return name, value if sep else None
    if word.startswith("-") and word != "-":
        return word[:2], word[2:].removeprefix("=") or None
    return None, None


def strip_wrapper_prefix(words: list[str]) -> list[str]:
    """The words from the executed program on (:func:`program_start`), its path form intact.

    :func:`canonical_leader` reduces the program word to its basename at the compare site. A
    read-only inspection leader (``grep``/``rg``/``cat``) is not a wrapper, so the list is
    returned unchanged and its leader stays non-forge.
    """
    return words[program_start(words).index :]


def wrapper_prefix_len(words: list[str]) -> int:
    """Number of leading env/cd/wrapper tokens :func:`strip_wrapper_prefix` consumes.

    Lets a caller slice a PARALLEL list (the verbatim ``raw`` spans the body
    resolver reads) by the same amount as ``words`` so the two stay index-aligned
    after the benign-prefix strip -- the body walkers then see the real forge
    argv with its ``raw`` spans intact.
    """
    return len(words) - len(strip_wrapper_prefix(words))


def canonical_forge_leader(words: list[str]) -> str:
    """Return the canonical (basename) leader of a segment after wrapper/env strip.

    The single canonicalisation the publish/leak detectors share: strip a benign
    env/cd/wrapper prefix (:func:`strip_wrapper_prefix`) then take the executed
    program's basename (:func:`canonical_leader`). ``""`` when the segment has no
    program word after stripping. Used at every leader-compare site so detection
    and body/secret EXTRACTION agree on which tool a segment invokes -- the
    canonicalisation whose absence let ``xargs gh`` / ``/usr/bin/gh`` / ``env gh``
    evade the gates.
    """
    rest = strip_wrapper_prefix(words)
    return canonical_leader(rest[0]) if rest else ""
