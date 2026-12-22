"""Pure parse of a shell command's words into the ``git`` call the git guards classify."""

from teatree.hooks._shell_lexer import read_shell

# git's leading global options that consume the NEXT token as their value, so the
# subcommand scanner skips two tokens for them (``git -C <path> checkout``).
GLOBAL_OPTS_WITH_VALUE = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
)

#: A git call: its global options as ``(name, value)`` pairs, its subcommand, and the subcommand's arguments.
type GitParts = tuple[list[tuple[str, str]], str, list[str]]


def executed_argvs(command: str) -> list[list[str]]:
    """The argv of every command *command* runs, substitutions included, without redirections or subshell brackets."""
    shell = read_shell(command)
    argvs = [list(segment.argv) for segment in shell.command_segments()]
    for body in shell.substitutions:
        argvs.extend(executed_argvs(body))
    return argvs


def git_parts(tokens: list[str]) -> GitParts | None:
    index = next((index for index, token in enumerate(tokens) if token.rsplit("/", 1)[-1] == "git"), None)
    if index is None:
        return None
    options: list[tuple[str, str]] = []
    cursor = index + 1
    while cursor < len(tokens):
        token = tokens[cursor]
        if not token.startswith("-"):
            return options, token, tokens[cursor + 1 :]
        name, joined, value = token.partition("=")
        if name in GLOBAL_OPTS_WITH_VALUE and not joined:
            value = tokens[cursor + 1] if cursor + 1 < len(tokens) else ""
            cursor += 1
        options.append((name, value))
        cursor += 1
    return None


def git_call(tokens: list[str]) -> tuple[str, list[str]] | None:
    parts = git_parts(tokens)
    return None if parts is None else (parts[1], parts[2])
