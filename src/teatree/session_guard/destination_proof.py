"""Where a push lands and what a command changes first, proven from the checkout and the command string.

Every proof answers "is this the plain case?": an unreadable input is `False`, never an empty yes.
"""

import os
import re
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePath

from teatree.agents.shell_wrapper import wrapper_script
from teatree.session_guard.command_inventory import CLI_ROWS, Destination
from teatree.session_guard.shell_argv import Argv
from teatree.session_guard.shell_segments import commands
from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.git_run import run_with_status
from teatree.utils.url_slug import ProjectLocation

SINGLE_VALUED_OPTIONS = (
    ("-R", "--repo"),
    ("-X", "--method", "--request"),
    ("-C",),
    *{row.names for row in CLI_ROWS.values() if row.destination is Destination.OPTION},
)
INERT_NAMES = frozenset({"GIT_TERMINAL_PROMPT", "NO_COLOR", "PAGER", "GIT_PAGER"})
INERT_WRAPPERS = frozenset({"timeout", "nice", "nohup", "time"})
LAUNCHER_WRAPPERS = frozenset({"uv"})
WRAPPERS = INERT_WRAPPERS | LAUNCHER_WRAPPERS | {"env", "sudo", "command", "exec"}
PUSH_FLAGS = frozenset(
    {"-u", "--set-upstream", "-f", "--force", "--force-with-lease", "--force-if-includes", "-n", "--dry-run", "-q"}
    | {"--quiet", "-v", "--verbose", "--porcelain", "--atomic", "--progress", "--no-progress", "-d", "--delete"}
    | {"-o", "--push-option", "--verify", "--thin", "--no-thin", "--signed", "--no-signed"}
)
GLAB_READ_VERBS = frozenset({"view", "list", "get", "status", "diff", "checks", "trace", "watch"})
GLAB_LOCAL_COMMANDS = frozenset({"help", "version", "completion", "check-update", "changelog"})
_CONFIG_KEYS = r"^(remote\..+\.(url|pushurl)|remote\.pushdefault|branch\..+\.(remote|pushremote))$"
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\+?=")
_PARAMETER_ASSIGNMENT = re.compile(r"\$\{([A-Za-z_]\w*):?=")
_CLUSTERED_PUSH_FLAGS = re.compile(r"-[ufnqvd]+")


class BuiltinClass(StrEnum):
    ENVIRONMENT = "environment"
    ASSIGNING = "assigning"
    DIRECTORY = "directory"
    SET = "set"
    SCRIPT = "script"
    INERT = "inert"


def _classes[Kind](names_by_kind: Mapping[Kind, str]) -> dict[str, Kind]:
    return {name: kind for kind, names in names_by_kind.items() for name in names.split()}


BUILTIN_CLASS = _classes(
    {
        BuiltinClass.ENVIRONMENT: ". alias declare enable export hash local popd pushd readonly source typeset unset",
        BuiltinClass.ASSIGNING: "getopts let mapfile printf read readarray",
        BuiltinClass.DIRECTORY: "cd",
        BuiltinClass.SET: "set",
        BuiltinClass.SCRIPT: "builtin command eval exec trap",
        BuiltinClass.INERT: ": [ bg bind break caller compgen complete compopt continue dirs disown echo exit false"
        " fc fg help history jobs kill logout pwd return shift shopt suspend test times true type ulimit umask"
        " unalias wait",
    }
)


def repo_slug(destination: str) -> str:
    return ProjectLocation.of(destination).path


@dataclass(frozen=True, slots=True)
class Remote:
    raw: str
    fetch: tuple[str, ...]
    push: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CheckoutRemotes:
    named: Mapping[str, Remote]
    default_push: str


type RemoteReader = Callable[[str], CheckoutRemotes | None]


def no_remotes(_directory: str) -> CheckoutRemotes | None:
    return None


def _git(directory: str, *arguments: str) -> str | None:
    result = run_with_status(repo=directory, args=list(arguments))
    return result.stdout if result.returncode == 0 else None


def live_remotes(directory: str) -> CheckoutRemotes | None:
    if not directory or _git(directory, "rev-parse", "--git-dir") is None:
        return None
    config = run_with_status(repo=directory, args=["config", "--null", "--get-regexp", _CONFIG_KEYS])
    if config.returncode not in {0, 1}:
        return None
    values = {key: value for key, _, value in (entry.partition("\n") for entry in config.stdout.split("\0") if entry)}
    named: dict[str, Remote] = {}
    for key in values:
        name = key.removeprefix("remote.").rpartition(".")[0]
        if key.startswith("remote.") and key.endswith((".url", ".pushurl")) and name not in named:
            fetch, push = (
                _git(directory, "remote", "get-url", *flags, name) for flags in (("--all",), ("--push", "--all"))
            )
            if fetch is None or push is None:
                return None
            named[name] = Remote(
                values.get(f"remote.{name}.url", ""), tuple(fetch.splitlines()), tuple(push.splitlines())
            )
    branch = (_git(directory, "symbolic-ref", "--short", "-q", "HEAD") or "").strip()
    pushed_to = (
        values.get(f"branch.{branch}.pushremote")
        or values.get("remote.pushdefault")
        or values.get(f"branch.{branch}.remote")
        or "origin"
    )
    return CheckoutRemotes(named, pushed_to)


def _place(url: str) -> tuple[str, str]:
    return host_from_remote(url), slug_from_remote(url).lstrip("/")


def push_lands_on_origin(remotes: CheckoutRemotes | None, remote: str) -> bool:
    if remotes is None or (remote and not re.fullmatch(r"\w[\w.-]*", remote)):
        return False
    pushed_to, origin = remotes.named.get(remote or remotes.default_push), remotes.named.get("origin")
    return bool(
        pushed_to
        and origin
        and origin.raw
        and pushed_to.push
        and all(_place(url) == _place(origin.raw) for url in pushed_to.push)
    )


def push_flags_known(flags: Iterable[str]) -> bool:
    return all(
        flag.partition("=")[0] in PUSH_FLAGS or _CLUSTERED_PUSH_FLAGS.fullmatch(flag) or flag.startswith("-o")
        for flag in flags
    )


def prefix_inert(prefix: tuple[str, ...], *, launcher: bool = False) -> bool:
    allowed = INERT_WRAPPERS | (LAUNCHER_WRAPPERS if launcher else frozenset())
    for token in prefix:
        name, equals, _ = token.partition("=")
        if equals and not token.startswith("-"):
            if name not in INERT_NAMES:
                return False
        elif PurePath(token).name in WRAPPERS - allowed or name == "--env-file":
            return False
    return True


def _leading_assignments(argv: list[str]) -> Iterator[str]:
    for word in argv:
        if not (found := _ASSIGNMENT.match(word)):
            return
        yield found[1]


def _exported(name: str, exported: Container[str] | None) -> bool:
    return exported is None or name in exported


def _changes_environment(tokens: list[str], exported: Container[str] | None) -> bool:
    name, arguments = PurePath(tokens[0]).name, tokens[1:]
    kind = BUILTIN_CLASS.get(name)
    if kind is BuiltinClass.SET:
        return "allexport" in arguments or any(re.fullmatch(r"[-+]\w*a\w*", argument) for argument in arguments)
    if kind is BuiltinClass.ASSIGNING and name == "printf":
        return "-v" in arguments[:-1] and _exported(arguments[arguments.index("-v") + 1], exported)
    if kind is BuiltinClass.ASSIGNING:
        return any(
            _exported(argument.partition("=")[0], exported) for argument in arguments if not argument.startswith("-")
        )
    return kind is BuiltinClass.ENVIRONMENT


class ShellState:
    @staticmethod
    def assigned_names(command: str) -> Iterator[str]:
        for argv in commands(command):
            for word in argv:
                yield from _PARAMETER_ASSIGNMENT.findall(word)
            yield from _leading_assignments(argv)
            if (script := wrapper_script(argv)) is not None:
                yield from ShellState.assigned_names(script)

    @staticmethod
    def environment_changed(programs: list[Argv], command: str, exported: Container[str] | None) -> bool:
        return any(_changes_environment(program.tokens, exported) for program in programs) or any(
            _exported(name, exported) for name in ShellState.assigned_names(command)
        )

    @staticmethod
    def resolve_directory(cwd: str, target: str) -> str:
        if not target or target == "-" or set(target) & set("$~`*?[{(\\"):
            return ""
        return os.path.normpath(Path(cwd) / target) if cwd or Path(target).is_absolute() else ""

    @staticmethod
    def after_cd(cwd: str, tokens: list[str]) -> str:
        operands = [word for word in tokens[1:] if word == "-" or not word.startswith("-")]
        return ShellState.resolve_directory(cwd, operands[0] if operands else "")
