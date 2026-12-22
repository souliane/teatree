"""The `git` privileged roles run: it runs nothing a slot put in a repo's or submodule's config, hooks or attributes."""

import functools
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Final, NoReturn

from teatree.agent_sandbox.git_guard_deployment import GuardDeployment, from_the_account
from teatree.core.push.identity_env_names import IDENTITY_ENV_NAMES
from teatree.forge_writer.rules import git_commands
from teatree.forge_writer.rules.git_options import (
    GlobalOptions,
    clone_config_entries,
    expands_to_push,
    program_option_refusal,
    resolved_alias,
)
from teatree.forge_writer.rules.git_options import parse as parse_global_options
from teatree.generation import PRIMARY_PROOF_VARIABLES
from teatree.hooks import push_proof
from teatree.utils.forge import PUSH_REMOTE_ENV_PREFIX, PUSH_TOKEN_ENV
from teatree.utils.git_containment.process import run_git as _run
from teatree.utils.git_containment.repository import (
    EMPTY_TREE,
    FORCED,
    NO_BUILTIN_FSMONITOR,
    TRUSTED_PATH,
    Contained,
    GuardRefusalError,
    is_listed,
    overrides,
    refusal,
    repository_entries,
    submodule_entries,
)

__all__ = ["EMPTY_TREE", "FORCED", "TRUSTED_PATH", "GuardRefusalError", "guarded_command", "main", "refusal"]

EX_UNAVAILABLE = 127
KEPT_GIT_VARIABLES = frozenset(
    {
        *IDENTITY_ENV_NAMES,
        "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_DATE",
        "GIT_TERMINAL_PROMPT",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
    }
)
PUSH_CREDENTIALS = frozenset(PUSH_TOKEN_ENV.values())
# The image's clone dir and generation let the credential helper the git starts resolve the image's own data dir.
KEPT_VARIABLES = KEPT_GIT_VARIABLES | {
    *PUSH_CREDENTIALS,
    *PRIMARY_PROOF_VARIABLES,
    "LANG",
    "TERM",
    "TZ",
    "TMPDIR",
    "SSH_AUTH_SOCK",
}
GLOBAL_CONFIG_NAME = ".gitconfig"
COMMAND_LINE_KEYS = re.compile(
    r"^(push\.(default|pushOption)|remote\.(pushDefault|[^.]+\.pushurl)|branch\.[^.]+\.pushRemote|alias\..+"
    r"|color\..+|advice\..+|core\.(quotepath|abbrev|autocrlf|safecrlf|whitespace)|init\.defaultBranch"
    r"|protocol\.version|http\.lowSpeed(Limit|Time))$",
    re.IGNORECASE,
)
# prek's own pinned keys: the value, and the one subcommand it is served for (None: any)
PINNED_COMMAND_LINE_VALUES: Final[Mapping[tuple[str, str], str | None]] = {
    NO_BUILTIN_FSMONITOR: None,
    ("init.defaultobjectformat", ""): "init",
}
# a value no argument can hold, for a setting whose value the guard cannot read
NO_VALUE: Final = "\0"
REPOSITORY_OPTIONS = frozenset({"-C", "--git-dir", "--work-tree"})
PUSH_VET_SECONDS = 60
TIMED_OUT = 124


def repository_options(args: Sequence[str]) -> list[str]:
    return [
        word
        for option in parse_global_options(args).options
        if option.name in REPOSITORY_OPTIONS
        for word in option.spelled
    ]


def _is_pinned(name: str, value: str, subcommand: str | None) -> bool:
    key = (name.lower(), value)
    return key in PINNED_COMMAND_LINE_VALUES and PINNED_COMMAND_LINE_VALUES[key] in {None, subcommand}


def _is_listed_on_the_command_line(name: str, value: str, subcommand: str | None) -> bool:
    return bool(is_listed(name) or COMMAND_LINE_KEYS.match(name) or _is_pinned(name, value, subcommand))


def command_line_refusal(entries: Iterable[tuple[str, str]], subcommand: str | None) -> str | None:
    unlisted = {name for name, value in entries if not _is_listed_on_the_command_line(name, value, subcommand)}
    return f"the command line sets {', '.join(sorted(unlisted))}, which the guard does not list" if unlisted else None


def _global_config_entries(parsed: GlobalOptions) -> list[tuple[str, str]]:
    return [
        (key, value if option.name == "-c" and "=" in option.value else NO_VALUE)
        for option, key, value in parsed.config_options
    ]


def _captured(
    real: str,
    options: Sequence[str],
    argv: Sequence[str],
    env: Mapping[str, str],
    *,
    said: Callable[[str], object] | None = None,
) -> tuple[int, str]:
    try:
        done = _run(real, options, *argv, env={**env, "GIT_TERMINAL_PROMPT": "0"}, timeout=PUSH_VET_SECONDS)
    except TimeoutError:
        if said:
            said(f"{argv[0]} timed out after {PUSH_VET_SECONDS}s")
        return TIMED_OUT, ""
    shown = os.fsdecode(done.stdout)
    if said and done.returncode != 0 and "\t" not in shown and (message := os.fsdecode(done.stderr).strip()):
        said(message)
    return done.returncode, shown


def _forge_login(real: str, prefix: Sequence[str], api: str, project: str, env: Mapping[str, str]) -> str:
    from teatree.agent_sandbox.ci_config_path import credential_request, password_of

    try:
        asked = _run(
            real,
            prefix,
            "credential",
            "fill",
            env={**env, "GIT_TERMINAL_PROMPT": "0"},
            timeout=PUSH_VET_SECONDS,
            stdin=credential_request(api, project).encode(),
        )
    except TimeoutError:
        return ""
    return password_of(os.fsdecode(asked.stdout)) if asked.returncode == 0 else ""


def _command_refusal(
    deployment: GuardDeployment,
    settings: Sequence[str],
    args: list[str],
    parsed: GlobalOptions,
    env: Mapping[str, str],
) -> str:
    real = deployment.real_git
    index = parsed.subcommand
    if index is None:
        return ""
    prefix = [*args[:index], *settings]

    def read(*argv: str) -> tuple[int, str]:
        return _captured(real, prefix, argv, env)

    alias_read = functools.cache(read)
    name = args[index]
    if name in parsed.alias_names or (name != "push" and expands_to_push(alias_read, name)):
        return f"{name} is an alias that expands to a push or runs a shell, which the push rules cannot vet"
    subcommand, alias_arguments = resolved_alias(alias_read, name)
    words = [*alias_arguments, *args[index + 1 :]]
    if reason := git_commands.refusal(subcommand, words) or program_option_refusal(subcommand, words):
        return reason
    if name != "push":
        return ""

    from teatree.agent_sandbox.ci_config_path import forge_ci_path
    from teatree.config.repos_row import pin
    from teatree.forge_writer.rules.push import NOTE_PREFIX, Notes, push_refusal
    from teatree.forge_writer.rules.push_arguments import carries_ci_skip

    declarations = deployment.declarations(env)
    pin(declarations)
    if not declarations.readable:
        sys.stderr.write(
            f"git: warning: the repository declarations could not be read ({declarations.reason}); "
            "the push rules govern every project\n"
        )

    def note(line: str) -> None:
        sys.stderr.write(f"{NOTE_PREFIX}{' '.join(line.split())}\n")

    def dry_run(push_args: Sequence[str]) -> tuple[int, str]:
        return _captured(real, prefix, ["push", *push_args], env, said=note)

    ci_path = forge_ci_path(
        deployment.forge_api, lambda project: _forge_login(real, prefix, deployment.forge_api, project, env)
    )
    push_words = args[index + 1 :]

    def proved(ref: str, sha: str) -> bool:
        return push_proof.claim(deployment.home, ref=ref, sha=sha, ci_skip=carries_ci_skip(push_words))

    carried = functools.partial(push_proof.claim_carried, deployment.home)
    pinned: list[str] = []
    reason = push_refusal(read, dry_run, push_words, ci_path, notes=Notes(note, proved, carried, pinned.extend))
    args[index + 1 :] = pinned or push_words
    return reason


def trusted_environment(env: Mapping[str, str], deployment: GuardDeployment) -> dict[str, str]:
    kept = {
        name: value
        for name, value in env.items()
        if name in KEPT_VARIABLES or name.startswith(("LC_", PUSH_REMOTE_ENV_PREFIX))
    }
    return {
        **kept,
        **deployment.helper_settings,
        "HOME": str(deployment.home),
        **Contained.base_environment(deployment.home / GLOBAL_CONFIG_NAME),
    }


def _subcommand_config(args: Sequence[str], parsed: GlobalOptions) -> list[tuple[str, str]]:
    index = parsed.subcommand
    if index is None or args[index] != "clone":
        return []
    return clone_config_entries(args[index + 1 :])


def guarded_command(
    args: Sequence[str], env: Mapping[str, str], *, deployment: GuardDeployment
) -> tuple[list[str], dict[str, str]]:
    real = deployment.real_git
    if not os.access(real, os.X_OK):
        msg = f"{real} is not an executable git, and the guard will not run git without its overrides"
        raise GuardRefusalError(msg)
    args = list(args)
    parsed = parse_global_options(args)
    if parsed.refusal:
        raise GuardRefusalError(parsed.refusal)
    base_env = trusted_environment(env, deployment)
    options = repository_options(args)
    repository = repository_entries(real, options, base_env)
    submodules = submodule_entries(real, options, base_env)
    if (reason := refusal(repository, submodules)) is not None:
        raise GuardRefusalError(reason)
    # only the global -c carries its value: --config-env and a clone's own -c are read by name alone
    clone_entries = [(key, NO_VALUE) for key, _value in _subcommand_config(args, parsed)]
    command_line = [*_global_config_entries(parsed), *clone_entries]
    subcommand = args[parsed.subcommand] if parsed.subcommand is not None else None
    if (reason := command_line_refusal(command_line, subcommand)) is not None:
        raise GuardRefusalError(reason)
    settings = overrides(real, [*repository, *submodules, *command_line], base_env)
    if reason := _command_refusal(deployment, settings, args, parsed, {**base_env, **Contained.ENVIRONMENT}):
        raise GuardRefusalError(reason)
    guarded_env = {**base_env, **Contained.environment(subcommand)}
    if parsed.subcommand is None:
        return [real, *settings, *args], guarded_env
    return [real, *args[: parsed.subcommand], *settings, *args[parsed.subcommand :]], guarded_env


def _replace_process(command: list[str], env: dict[str, str]) -> NoReturn:
    os.execve(command[0], command, env)  # noqa: S606 — replaces this process with the trusted git


def _refusals() -> tuple[type[Exception], ...]:
    """What ends in a refusal message; read while one propagates, so a plain command never loads the row reader."""
    from teatree.config.repos_row import DeclaredReposError

    return GuardRefusalError, DeclaredReposError


def main(argv: Sequence[str] | None = None, *, deployment: GuardDeployment | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    deployment = deployment or from_the_account()
    index = parse_global_options(args).subcommand
    sys.stderr.write(deployment.warning("" if index is None else args[index]))
    try:
        command, env = guarded_command(args, os.environ, deployment=deployment)
    except _refusals() as exc:
        sys.stderr.write(f"git: {exc}\n")
        return EX_UNAVAILABLE
    return _replace_process(command, env)


if __name__ == "__main__":
    sys.exit(main())
