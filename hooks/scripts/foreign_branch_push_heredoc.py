"""What executes a heredoc a command hands on, read through the wrapper that hands it the body."""

from typing import Final

from hooks.scripts.foreign_branch_push_shell import (
    SHELL_WRAPPERS,
    command_name,
    flatten_command,
    past_leaders,
    shell_payload,
)

# Leaders whose operand is NOT a literal script — `eval` re-expands it, `ssh`
# runs it elsewhere, `source` names a file — so parsing it is not parsing what runs.
SCRIPT_OPERAND_LEADERS: Final[frozenset[str]] = frozenset({"eval", "ssh", "source", "."})
# A heredoc reaching one of these is EXECUTED; fed to `cat`, `git commit -F -`,
# `gh` or `python3` it is data, and data is outside this gate's perimeter.
_HEREDOC_EXECUTORS: Final[frozenset[str]] = SHELL_WRAPPERS | SCRIPT_OPERAND_LEADERS
MAX_WRAPPER_DEPTH: Final[int] = 3


def heredoc_executor(consumer: tuple[str, ...], *, depth: int = 0) -> str:
    """What EXECUTES a heredoc handed to *consumer*, or ``""`` when the body is data.

    Resolved THROUGH the wrapper that hands the body on — ``docker exec -i box
    sh`` runs it, the same reach :func:`_wraps_a_shell_script` makes for a ``-c``
    payload; keying on the line's first word reads that as ``docker``, which
    executes nothing.
    """
    for index, word in enumerate(consumer):
        name = command_name(word)
        if name not in _HEREDOC_EXECUTORS:
            continue
        if name in SHELL_WRAPPERS and (payload := shell_payload(consumer, index)):
            return name if _script_reads_document(payload, depth) else ""
        return name
    return ""


def _script_reads_document(script: str, depth: int) -> bool:
    if depth >= MAX_WRAPPER_DEPTH:
        return True
    parsed = flatten_command(script)
    return parsed.unparsable or any(
        heredoc_executor(tuple(past_leaders(segment)), depth=depth + 1) for segment in parsed.segments
    )
