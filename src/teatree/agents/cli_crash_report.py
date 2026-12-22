"""What a crashed ``claude`` child wrote to stderr, folded into the SDK's exit error.

The SDK pipes the child's stderr only when ``ClaudeAgentOptions.stderr`` is set (otherwise the child inherits the
worker's own); without it the ``ProcessError`` carries a fixed placeholder and the real cause is lost.
"""

import asyncio
import logging
import signal
from collections import deque

from claude_agent_sdk import ProcessError

from teatree.failure_signatures import CLI_FAILED_WORDS, CLI_KILLED_WORDS
from teatree.utils.run import redact_secrets

logger = logging.getLogger(__name__)

TAIL_LINES = 20
LINE_CHARS = 400
NO_OUTPUT = "the process wrote no error output (none reached the worker within the drain window)"
DRAIN_SECONDS = 0.25


def exit_in_words(exit_code: int | None) -> str:
    if exit_code is None or exit_code >= 0:
        return CLI_FAILED_WORDS
    try:
        name = signal.Signals(-exit_code).name
    except ValueError:
        name = f"signal {-exit_code}"
    return f"{CLI_KILLED_WORDS}{name}"


class CliStderrTail:
    """The last masked lines the child wrote, fed by the SDK's ``options.stderr`` callback."""

    def __init__(self) -> None:
        self._lines: deque[str] = deque(maxlen=TAIL_LINES)

    def receive(self, line: str) -> None:
        masked = redact_secrets(line)
        logger.info("claude CLI stderr: %s", masked)
        self._lines.append(masked[-LINE_CHARS:])

    async def crash_error(self, crash: ProcessError) -> ProcessError:
        """Give the SDK's reader a bounded moment to drain the dead child's pipe, then name the exit and the tail."""
        await asyncio.sleep(DRAIN_SECONDS)
        return ProcessError(
            exit_in_words(crash.exit_code), exit_code=crash.exit_code, stderr="\n".join(self._lines) or NO_OUTPUT
        )
