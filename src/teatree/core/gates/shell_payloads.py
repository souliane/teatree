"""Script text a Bash command hands to a nested shell — heredocs, here-strings and piped echoes."""

from teatree.hooks._shell_lexer import Token, TokenKind, read_shell
from teatree.hooks.forge_subcommand import basename

SHELLS = frozenset({"sh", "bash", "zsh"})
_TEXT_COMMANDS = frozenset({"cat", "echo", "printf", "tee"})


def heredoc_scripts(command: str) -> list[str]:
    return [
        document.body.body
        for document in read_shell(command).document_commands()
        if any(_may_run_shell(argv) for argv in document.reachable_commands)
    ]


def _may_run_shell(argv: tuple[str, ...]) -> bool:
    return bool(argv and basename(argv[0]) not in _TEXT_COMMANDS and any(basename(word) in SHELLS for word in argv))


def here_strings(raws: list[str]) -> list[str]:
    if not any("<<<" in raw for raw in raws):
        return []
    return [
        operand.value
        for segment in read_shell(" ".join(raws)).command_segments()
        for operand in segment.here_string_operands()
        if operand is not None
    ]


def piped_shell_payloads(tokens: list[Token]) -> list[str]:
    payloads: list[str] = []
    for index, token in enumerate(tokens):
        if token.kind is not TokenKind.OP or token.value != "|":
            continue
        start = index - 1
        while start >= 0 and tokens[start].kind is TokenKind.WORD:
            start -= 1
        left = [part.value for part in tokens[start + 1 : index]]
        right = tokens[index + 1 :]
        if not left[1:] or not right or right[0].kind is not TokenKind.WORD:
            continue
        if basename(left[0]) not in {"echo", "printf"} or basename(right[0].value) not in SHELLS:
            continue
        payload = left[1:]
        if left[0] == "printf" and payload[0].startswith("%"):
            payload = payload[1:]
        payloads.append(" ".join(payload))
    return payloads


__all__ = ["SHELLS", "here_strings", "heredoc_scripts", "piped_shell_payloads"]
