import re
from collections.abc import Iterator
from pathlib import PurePath

from teatree.agents.shell_wrapper import SHELLS, program_argv, wrapper_script
from teatree.session_guard.cli_launcher import LAUNCHER_PROGRAMS, PYTHON_PROGRAM, t3_tokens
from teatree.session_guard.command_inventory import resolve_cli
from teatree.session_guard.git_commands import GitInvocation
from teatree.session_guard.shell_segments import commands

CLASSIFIED_PROGRAMS = frozenset({"glab", "gh", "git", "t3", "curl", "wget"})
ANCHORS = CLASSIFIED_PROGRAMS | SHELLS | LAUNCHER_PROGRAMS
# Read from `gh --help` 2.102.0 and `glab --help` 1.80.4: a word after the program outside these is an argument.
GH_COMMANDS = frozenset(
    {*("auth", "browse", "codespace", "discussion", "gist", "issue", "org", "pr", "project", "release", "repo")}
    | {*("skill", "cache", "run", "workflow", "co", "agent-task", "alias", "api", "attestation", "completion")}
    | {*("config", "copilot", "extension", "gpg-key", "label", "licenses", "preview", "ruleset", "search")}
    | {"secret", "ssh-key", "status", "variable"}
)
GLAB_COMMANDS = frozenset(
    {*("alias", "api", "auth", "changelog", "check-update", "ci", "cluster", "completion", "config", "deploy-key")}
    | {*("duo", "gpg-key", "help", "incident", "issue", "iteration", "job", "label", "mcp", "milestone", "mr")}
    | {*("opentofu", "release", "repo", "schedule", "securefile", "snippet", "ssh-key", "stack", "token", "user")}
    | {"variable", "version"}
)


def _first_word(tokens: list[str], value_flags: frozenset[str]) -> str:
    remaining = iter(tokens)
    for token in remaining:
        if not token.startswith("-"):
            return token
        if token in value_flags:
            next(remaining, None)
    return ""


def _confirmed(program: list[str], value_flags: frozenset[str]) -> bool:
    name, rest = PurePath(program[0]).name, program[1:]
    if name in {"glab", "gh"}:
        return _first_word(rest, value_flags) in (GLAB_COMMANDS if name == "glab" else GH_COMMANDS)
    if name == "t3":
        return any(call.row.action is not None for call in resolve_cli(rest))
    if name in {"curl", "wget"}:
        return any("://" in token for token in rest)
    if name == "git":
        return bool(rest) and GitInvocation.parse(program).unproven
    return wrapper_script(program) is not None


NAME_LOOKUPS = frozenset({"which", "type", "whereis"})
# Tools a lookup may name; none of them is a git, glab or gh verb, so no order of them pushes, merges or posts.
LOOKUP_TOOL_NAMES = frozenset(
    {"docker", "glab", "gh", "git", "prek", "shellcheck", "shfmt", "bats", "jq", "uv", "python", "python3"}
    | {"node", "npm", "npx", "ruff", "pytest", "make"}
)
_LOOKUP_FLAG = re.compile(r"-[A-Za-z]")


def _tool_name_lookup(program: list[str]) -> bool:
    return program[0] in NAME_LOOKUPS and all(
        word in LOOKUP_TOOL_NAMES or _LOOKUP_FLAG.fullmatch(word) for word in program[1:]
    )


def embedded_programs(program: list[str], value_flags: frozenset[str]) -> Iterator[list[str]]:
    """Each tail of an unclassified program's argv that begins a classified program with a real command after it."""
    if PurePath(program[0]).name in ANCHORS or _tool_name_lookup(program):
        return
    for index in range(1, len(program)):
        name = PurePath(program[index]).name
        if name not in ANCHORS and not PYTHON_PROGRAM.fullmatch(name):
            continue
        tail = program[index:]
        if (resolved := t3_tokens(program_argv(tail))) and _confirmed(resolved, value_flags):
            yield tail


def command_assignments(command: str) -> Iterator[tuple[str, str]]:
    for argv in commands(command):
        bare = program_argv(argv)
        words = argv[: len(argv) - len(bare)]
        if bare and bare[0] in {"export", "declare", "local", "typeset", "readonly"}:
            words.extend(bare[1:])
        for word in words:
            if match := re.fullmatch(r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\+?=(.*)", word, re.DOTALL):
                yield match[1], match[2]
        if (script := wrapper_script(argv)) is not None:
            yield from command_assignments(script)


def assignment_programs(command: str, value_flags: frozenset[str]) -> Iterator[str]:
    for _name, value in command_assignments(command):
        for raw in commands(value):
            program = t3_tokens(program_argv(raw))
            if (
                program
                and (PurePath(program[0]).name in ANCHORS or PYTHON_PROGRAM.fullmatch(PurePath(program[0]).name))
                and _confirmed(program, value_flags)
            ) or bool(list(embedded_programs(raw, value_flags))):
                yield value
                break
