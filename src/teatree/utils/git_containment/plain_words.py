"""Which words of a git call git takes plainly, read deny-by-default for the options that can change what git runs.

Before the verb, and for ``clone``, ``init``, ``submodule`` and ``config``, every option must be one listed here,
after git's own reading of a long option by unique prefix, and a subcommand must be a listed one. A short cluster
that bundles a setting letter, a setting that is not plain, and a ``config`` write any word of which is a key that is
not plain are not taken plainly either. Any other verb's options are read by the rules that care about them.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from teatree.utils.git_containment.argv import NO_REPLACE

#: The settings git may be given that change how it labels, colours or advises, never what it runs; every other one
#: (a pager, an editor, a helper, an alias, a hooks path) may run a command.
PLAIN_SETTINGS: Final = frozenset({"user.name", "user.email", "core.quotepath", "init.defaultbranch"})
_PLAIN_SETTING_SECTIONS: Final = ("color.", "advice.")
#: A configuration key: a section, an optional subsection, and a name.
_KEY: Final = re.compile(r"[A-Za-z][\w-]*\.(?:[^\s=]*\.)?[A-Za-z][\w-]*")
_END_OF_OPTIONS: Final = "--"


def _names(*names: str) -> frozenset[str]:
    return frozenset(names)


@dataclass(frozen=True, slots=True)
class Options:
    """The options one git verb is read with, the ones whose value is a setting, and the subcommands it takes."""

    switches: frozenset[str] = frozenset()
    valued: frozenset[str] = frozenset()
    #: Switches that also take a value after ``=``.
    optional: frozenset[str] = frozenset()
    #: Valued options whose value is a ``key=value`` setting, which must be plain.
    settings: frozenset[str] = frozenset()
    subcommands: frozenset[str] = frozenset()

    def long_name(self, name: str) -> str | None:
        """*name*, or the one listed long option it is a unique prefix of, as git reads it; ``None`` when none is."""
        listed = {option for option in self.switches | self.valued | self.optional if option.startswith("--")}
        if name in listed:
            return name
        found = [option for option in listed if option.startswith(name)]
        return found[0] if len(found) == 1 and len(name) > len(_END_OF_OPTIONS) else None


_GLOBAL: Final = Options(
    _names("--no-pager", "-p", "--paginate", "-P", "--bare", NO_REPLACE, "--no-lazy-fetch", "--no-advice")
    | _names("--no-optional-locks", "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs")
    | _names("--icase-pathspecs", "--version", "-v", "--help", "-h", "--html-path", "--man-path", "--info-path")
    | _names("--exec-path"),
    _names("-C", "-c", "--config-env"),
    optional=_names("--list-cmds"),
    settings=_names("-c", "--config-env"),
)
_VERBS: Final = {
    "clone": Options(
        _names("--quiet", "-q", "--verbose", "-v", "--progress", "--no-checkout", "-n", "--single-branch")
        | _names("--no-single-branch", "--no-tags", "--tags", "--recurse-submodules", "--no-recurse-submodules")
        | _names("--shallow-submodules", "--no-shallow-submodules", "--sparse", "--bare", "--remote-submodules"),
        _names("--branch", "-b", "--origin", "-o", "--depth", "--shallow-since", "--shallow-exclude", "--filter")
        | _names("--jobs", "-j", "--config", "-c"),
        settings=_names("--config", "-c"),
    ),
    "init": Options(
        _names("--quiet", "-q", "--bare"),
        _names("--initial-branch", "-b", "--object-format", "--ref-format"),
        optional=_names("--shared"),
    ),
    "submodule": Options(
        _names("--quiet", "-q", "--init", "--remote", "--recursive", "--no-fetch", "-N", "--checkout", "--rebase")
        | _names("--merge", "--recommend-shallow", "--no-recommend-shallow", "--single-branch", "--no-single-branch")
        | _names("--force", "-f", "--cached", "--all"),
        _names("--depth", "--jobs", "-j", "--branch", "-b", "--name", "--filter"),
        subcommands=_names("update", "init", "status", "sync", "summary", "deinit", "absorbgitdirs", "add")
        | _names("set-branch", "set-url"),
    ),
    "config": Options(
        _names("--global", "--local", "--system", "--worktree", "--bool", "--int", "--bool-or-int", "--path")
        | _names("--expiry-date", "--null", "-z", "--name-only", "--show-origin", "--show-scope", "--get")
        | _names("--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l", "--add", "--unset", "--unset-all")
        | _names("--replace-all", "--fixed-value", "--all", "--regexp", "--includes", "--no-includes"),
        _names("--file", "-f", "--blob", "--type", "--default", "--comment", "--value", "--url"),
        subcommands=_names("get", "list", "set", "unset"),
    ),
}
_CONFIG = "config"
_CONFIG_READ_COMMANDS: Final = frozenset({"get", "list"})
_CONFIG_READ_OPTIONS: Final = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"})
_CONFIG_WRITES: Final = frozenset({"--add", "--replace-all", "--unset", "--unset-all", "set", "unset"})


def _plain(setting: str) -> bool:
    key = setting.partition("=")[0].casefold()
    return key in PLAIN_SETTINGS or key.startswith(_PLAIN_SETTING_SECTIONS)


def config_reads(words: Sequence[str]) -> bool:
    """Whether ``git config`` *words* read: ``get``/``list`` right after ``config``, or a read option before the key."""
    if any(word in _CONFIG_WRITES for word in words):
        return False
    if words[:1] and words[0] in _CONFIG_READ_COMMANDS:
        return True
    remaining = iter(words)
    for word in remaining:
        if (_VERBS[_CONFIG].long_name(word) or word) in _CONFIG_READ_OPTIONS:
            return True
        if not word.startswith("-"):
            return False
        if (_VERBS[_CONFIG].long_name(word) or word) in _VERBS[_CONFIG].valued:
            next(remaining, None)
    return False


@dataclass(frozen=True, slots=True)
class _Read:
    """What one option word read as: what in it is not plain (empty when it is), and how many words it took."""

    unplain: str
    taken: int


def _long(options: Options, word: str, following: str | None) -> _Read:
    name, equals, attached = word.partition("=")
    known = options.long_name(name)
    if known is None or (equals and known in options.switches):
        return _Read(word, 1)
    if known not in options.valued:
        return _Read("", 1)
    value = attached if equals else following
    if value is None:
        return _Read(word, 1)
    taken = 1 if equals else 2
    if known in options.settings and not _plain(value):
        return _Read(word if equals else f"{word} {value}", taken)
    return _Read("", taken)


def _short(options: Options, word: str, following: str | None) -> _Read:
    letters = word[1:]
    for position, letter in enumerate(letters):
        flag = f"-{letter}"
        if flag in options.settings and len(letters) > 1:
            return _Read(word, 1)
        if flag in options.valued:
            value = letters[position + 1 :] or following
            if value is None:
                return _Read(word, 1)
            if flag in options.settings and not _plain(value):
                return _Read(f"{word} {value}", 2)
            return _Read("", 1 if letters[position + 1 :] else 2)
        if flag not in options.switches:
            return _Read(word, 1)
    return _Read("", 1)


def _option(options: Options, words: Sequence[str], index: int) -> _Read:
    following = words[index + 1] if index + 1 < len(words) else None
    word = words[index]
    return _long(options, word, following) if word.startswith("--") else _short(options, word, following)


def _verb_unplain(verb: str, options: Options, rest: Sequence[str]) -> str | None:
    index, positional = 0, []
    while index < len(rest):
        word = rest[index]
        if word == _END_OF_OPTIONS:
            positional.extend(rest[index + 1 :])
            break
        if not word.startswith("-") or word == "-":
            positional.append(word)
            index += 1
            continue
        read = _option(options, rest, index)
        if read.unplain:
            return f"{verb} {read.unplain}"
        index += read.taken
    first = positional[0] if positional else ""
    if options.subcommands and verb != _CONFIG and first not in options.subcommands:
        return f"{verb} {first or 'with no subcommand'}"
    if verb == _CONFIG:
        return _config_unplain(rest, first)
    return None


def _config_unplain(rest: Sequence[str], first: str) -> str | None:
    if first and first not in _VERBS[_CONFIG].subcommands and _KEY.fullmatch(first) is None:
        return f"config {first}"
    if config_reads(rest):
        return None
    key = next((word for word in rest if _KEY.fullmatch(word) and not _plain(word)), None)
    return f"config {key}" if key else None


def unplain_word(cmd: Sequence[str]) -> str | None:
    """What in a git call git does not take plainly, else ``None``: it may change what git runs or where it looks."""
    index = 1
    while index < len(cmd) and cmd[index].startswith("-"):
        read = _option(_GLOBAL, cmd, index)
        if read.unplain:
            return read.unplain
        index += read.taken
    if index >= len(cmd):
        return None
    verb = cmd[index]
    options = _VERBS.get(verb)
    return _verb_unplain(verb, options, cmd[index + 1 :]) if options is not None else None
