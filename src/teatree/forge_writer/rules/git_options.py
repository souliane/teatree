from collections.abc import Callable, Sequence
from typing import Final, NamedTuple

from teatree.utils.git_containment.argv import NO_REPLACE
from teatree.utils.git_containment.program_options import PROGRAM_OPTIONS

TAKES_A_VALUE: Final = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
VALUE_ONLY_JOINED: Final = frozenset({"--list-cmds"})
FLAGS: Final = frozenset(
    {
        "-v",
        "--version",
        "-h",
        "--help",
        "-p",
        "--paginate",
        "-P",
        "--no-pager",
        NO_REPLACE,
        "--no-lazy-fetch",
        "--no-optional-locks",
        "--no-advice",
        "--bare",
        "--literal-pathspecs",
        "--no-literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
        "--html-path",
        "--man-path",
        "--info-path",
        "--exec-path",
    }
)
ALIAS_PREFIX: Final = "alias."
ALIAS_DEPTH: Final = 5
SHELL_ALIAS: Final = "!"
CONFIG_OPTIONS: Final = frozenset({"-c", "--config-env"})
CLONE_UPLOAD_PACK: Final = "-u"
CLONE_CONFIG_SHORT: Final = frozenset({"-c"})
CLONE_CONFIG_LONG: Final = "--config"


class Option(NamedTuple):
    name: str
    value: str
    spelled: tuple[str, ...]


class GlobalOptions(NamedTuple):
    options: tuple[Option, ...]
    subcommand: int | None
    refusal: str

    @property
    def config_options(self) -> list[tuple[Option, str, str]]:
        return [
            (option, key, value)
            for option in self.options
            if option.name in CONFIG_OPTIONS
            for key, _equals, value in [option.value.partition("=")]
        ]

    @property
    def config_entries(self) -> list[tuple[str, str]]:
        return [(key, value) for _option, key, value in self.config_options]

    @property
    def alias_names(self) -> set[str]:
        keys = (key.lower() for key, _value in self.config_entries)
        return {key.removeprefix(ALIAS_PREFIX) for key in keys if key.startswith(ALIAS_PREFIX)}


def parse(args: Sequence[str]) -> GlobalOptions:
    options: list[Option] = []
    index = 0
    while index < len(args):
        word = args[index]
        if not word.startswith("-"):
            return GlobalOptions(tuple(options), index, "")
        name, joined, value = word.partition("=")
        if word in TAKES_A_VALUE:
            if index + 1 == len(args):
                return GlobalOptions(tuple(options), None, f"{word} is missing its value")
            options.append(Option(word, args[index + 1], (word, args[index + 1])))
            index += 2
        elif joined and name.startswith("--") and (name in TAKES_A_VALUE or name in VALUE_ONLY_JOINED):
            options.append(Option(name, value, (word,)))
            index += 1
        elif word in FLAGS:
            options.append(Option(word, "", (word,)))
            index += 1
        else:
            return GlobalOptions(tuple(options), None, f"{word} is not a git option the guard knows")
    return GlobalOptions(tuple(options), None, "")


def _alias_words(text: str) -> list[str] | None:
    from teatree.hooks._shell_lexer import split_words  # aliases alone; a plain guarded git skips it

    if text.lstrip().startswith(SHELL_ALIAS):
        return None
    try:
        return split_words(text)
    except ValueError:
        return None


def program_option_refusal(subcommand: str, arguments: Sequence[str]) -> str:
    for word in arguments:
        if word == "--":
            break
        key = word.partition("=")[0].lower()
        if key.startswith("--") and any(option.startswith(key) for option in PROGRAM_OPTIONS):
            return f"{key} names a program for git to run, which the guard does not let a caller choose"
        if subcommand == "clone" and key.startswith("-") and not key.startswith("--") and len(key) > len("-u"):
            return f"{word} bundles short clone options, which the guard does not follow"
        if subcommand == "clone" and key == CLONE_UPLOAD_PACK:
            return f"{key} names a program for git to run, which the guard does not let a caller choose"
    return ""


def clone_config_entries(arguments: Sequence[str]) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    words = iter(arguments)
    for word in words:
        if word == "--":
            break
        name, joined, value = word.partition("=")
        if word in CLONE_CONFIG_SHORT or (name.startswith("--") and CLONE_CONFIG_LONG.startswith(name) and not joined):
            value = next(words, "")
        elif not (joined and name.startswith("--") and CLONE_CONFIG_LONG.startswith(name)):
            continue
        key, _equals, setting = value.partition("=")
        entries.append((key, setting))
    return entries


def resolved_alias(read: Callable[..., tuple[int, str]], name: str, depth: int = 0) -> tuple[str, list[str]]:
    code, text = read("config", "--get", f"alias.{name}")
    words = _alias_words(text) if code == 0 and text.strip() and depth <= ALIAS_DEPTH else None
    parsed = parse(words) if words else None
    if words is None or parsed is None or parsed.subcommand is None:
        return name, []
    target, rest = words[parsed.subcommand], words[parsed.subcommand + 1 :]
    if target == name:
        return target, rest
    final, inherited = resolved_alias(read, target, depth + 1)
    return final, [*inherited, *rest]


def expands_to_push(read: Callable[..., tuple[int, str]], name: str, depth: int = 0) -> bool:
    if depth > ALIAS_DEPTH:
        return True
    code, text = read("config", "--get", f"alias.{name}")
    if code != 0 or not text.strip():
        return False
    if (words := _alias_words(text)) is None:
        return True
    parsed = parse(words)
    if parsed.refusal or parsed.config_entries:
        return True
    if parsed.subcommand is None:
        return False
    target = words[parsed.subcommand]
    return target == "push" or (target != name and expands_to_push(read, target, depth + 1))
