"""A finished child's status as a shell reports it: 128 plus the signal that ended it, otherwise its own code."""

from typing import Final

SIGNAL_STATUS: Final = 128


def exit_status(returncode: int) -> int:
    return SIGNAL_STATUS - returncode if returncode < 0 else returncode
