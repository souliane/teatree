"""The options each read-only program is known to take without writing a file or running another program.

Allowlist, not denylist: an option missing from a program's spec (an abbreviation, an attached value of an unknown
flag, a flag a newer release added) makes the call not a plain read. A program that can run a command or write a
file through its arguments or a script it is given (sed, awk, xargs, find's actions, tar, a pager) has no spec.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReaderFlags:
    #: Short flags that take no value; they may be clustered (``-rn``).
    switches: str = ""
    #: Short flags that take a value, attached (``-n5``) or as the next word.
    valued: str = ""
    long_switches: frozenset[str] = frozenset()
    #: Long options that take a value, after ``=`` or as the next word.
    long_valued: frozenset[str] = frozenset()
    #: Long options that take two values as the next two words.
    long_pairs: frozenset[str] = frozenset()
    #: ``-20`` as a count, as head and tail take it.
    numeric: bool = False
    #: The most operands it takes before one would be written to; ``None`` is any number.
    max_operands: int | None = None


def _long(*names: str) -> frozenset[str]:
    return frozenset(f"--{name}" for name in names)


_GREP = ReaderFlags(
    switches="ivnclLhHoqswxEFGPrRzaIZbTU",
    valued="ABCefmd",
    long_switches=_long(
        "ignore-case",
        "invert-match",
        "line-number",
        "count",
        "files-with-matches",
        "files-without-match",
        "no-filename",
        "with-filename",
        "only-matching",
        "quiet",
        "silent",
        "no-messages",
        "word-regexp",
        "line-regexp",
        "extended-regexp",
        "fixed-strings",
        "basic-regexp",
        "perl-regexp",
        "recursive",
        "dereference-recursive",
        "null",
        "null-data",
        "text",
        "byte-offset",
        "initial-tab",
        "color",
        "colour",
    ),
    long_valued=_long(
        "after-context",
        "before-context",
        "context",
        "regexp",
        "file",
        "max-count",
        "include",
        "exclude",
        "exclude-dir",
        "color",
        "colour",
        "binary-files",
        "label",
    ),
)
_HEAD_TAIL = ReaderFlags(switches="qvz", valued="nc", long_valued=_long("lines", "bytes"), numeric=True)
_SUMS = ReaderFlags(
    switches="bctwz", valued="a", long_switches=_long("check", "binary", "text", "tag", "quiet", "status")
)

READER_FLAGS: Mapping[str, ReaderFlags] = {
    "cat": ReaderFlags(switches="nbsAETvetu"),
    "grep": _GREP,
    "egrep": _GREP,
    "fgrep": _GREP,
    "head": _HEAD_TAIL,
    "tail": _HEAD_TAIL,
    "jq": ReaderFlags(
        switches="rjcsneSCMa",
        valued="f",
        long_switches=_long(
            "raw-output",
            "join-output",
            "compact-output",
            "slurp",
            "null-input",
            "exit-status",
            "sort-keys",
            "color-output",
            "monochrome-output",
            "ascii-output",
            "tab",
            "raw-input",
        ),
        long_valued=_long("indent", "from-file"),
        long_pairs=_long("arg", "argjson", "rawfile", "slurpfile"),
    ),
    "wc": ReaderFlags(switches="lwcmL", long_switches=_long("lines", "words", "bytes", "chars", "max-line-length")),
    "cut": ReaderFlags(switches="snz", valued="dfcb", long_valued=_long("delimiter", "fields", "characters", "bytes")),
    "tr": ReaderFlags(switches="dscC", max_operands=2),
    "nl": ReaderFlags(switches="p", valued="bnwsvi"),
    "od": ReaderFlags(switches="bcdosxv", valued="AtNj"),
    "diff": ReaderFlags(
        switches="uqrNwbBiyap",
        valued="U",
        long_switches=_long("brief", "recursive", "new-file", "ignore-all-space", "ignore-case", "side-by-side"),
        long_valued=_long("unified", "label"),
    ),
    "cmp": ReaderFlags(switches="lsb", valued="n"),
    "file": ReaderFlags(switches="bLzi", long_switches=_long("brief", "mime", "mime-type", "dereference")),
    "stat": ReaderFlags(
        switches="Lft", valued="c", long_switches=_long("dereference", "terse"), long_valued=_long("format")
    ),
    "ls": ReaderFlags(switches="laAhtrSR1dFiGnogpsuc", long_switches=_long("color", "all"), long_valued=_long("color")),
    "md5sum": _SUMS,
    "sha1sum": _SUMS,
    "sha256sum": _SUMS,
    "sha512sum": _SUMS,
    "shasum": _SUMS,
    "cksum": ReaderFlags(),
    "sort": ReaderFlags(
        switches="nrufbhVsgMcCdiz",
        valued="kt",
        long_switches=_long("numeric-sort", "reverse", "unique", "ignore-case", "human-numeric-sort", "stable"),
        long_valued=_long("key", "field-separator"),
    ),
    "base64": ReaderFlags(
        switches="dDi", valued="w", long_switches=_long("decode", "ignore-garbage"), long_valued=_long("wrap")
    ),
    "xxd": ReaderFlags(switches="pubie", valued="lscg", max_operands=1),
}


_GIT_HISTORY = ReaderFlags(
    switches="pwMb",
    valued="Un",
    long_switches=_long(
        "stat",
        "numstat",
        "shortstat",
        "name-only",
        "name-status",
        "oneline",
        "patch",
        "no-patch",
        "no-color",
        "cached",
        "staged",
        "no-ext-diff",
        "no-textconv",
        "abbrev-commit",
        "first-parent",
        "follow",
        "summary",
        "ignore-all-space",
        "reverse",
        "merges",
        "no-merges",
        "raw",
    ),
    long_valued=_long("unified", "format", "pretty", "max-count", "since", "until", "author", "date", "color"),
)
#: The git subcommands that only read a repository, each with the options it is known to read with.
GIT_READ_FLAGS: Mapping[str, ReaderFlags] = {
    "show": _GIT_HISTORY,
    "diff": _GIT_HISTORY,
    "log": _GIT_HISTORY,
    "blame": ReaderFlags(switches="lswe", valued="L"),
    "cat-file": ReaderFlags(switches="ptse"),
    "ls-files": ReaderFlags(switches="zcdmo", long_switches=_long("cached", "modified", "others")),
    "ls-tree": ReaderFlags(switches="rtdz", long_switches=_long("name-only", "full-tree")),
}


def operands(program: str, args: Sequence[str]) -> list[str] | None:
    """The operands of *args* when every option is on *program*'s list, else ``None``; also for an unlisted program."""
    spec = READER_FLAGS.get(program)
    return None if spec is None else operands_of(spec, args)


def operands_of(spec: ReaderFlags, args: Sequence[str]) -> list[str] | None:
    """The operands of *args* when every option is on *spec*, else ``None``."""
    found: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            found.extend(args[index + 1 :])
            break
        taken = _option_words(spec, arg) if arg.startswith("-") and arg != "-" else 0
        if taken is None:
            return None
        if taken == 0:
            found.append(arg)
        index += max(taken, 1)
    if spec.max_operands is not None and len(found) > spec.max_operands:
        return None
    return found


def _option_words(spec: ReaderFlags, arg: str) -> int | None:
    """How many words the option *arg* uses (itself and its values), or ``None`` when it is not on the list."""
    return _long_option_words(spec, arg) if arg.startswith("--") else _short_option_words(spec, arg[1:])


def _long_option_words(spec: ReaderFlags, arg: str) -> int | None:
    name, equals, _value = arg.partition("=")
    if equals:
        return 1 if name in spec.long_valued else None
    if name in spec.long_pairs:
        return 3
    if name in spec.long_switches:
        return 1
    return 2 if name in spec.long_valued else None


def _short_option_words(spec: ReaderFlags, cluster: str) -> int | None:
    if spec.numeric and cluster.isdigit():
        return 1
    for position, flag in enumerate(cluster):
        if flag in spec.valued:
            return 1 if cluster[position + 1 :] else 2
        if flag not in spec.switches:
            return None
    return 1
