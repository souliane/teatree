"""A command that a container exec starts keeps being that launch."""

import os
from collections.abc import Mapping, Sequence

#: ``getppid()`` of a process started from outside this PID namespace.
_OUTSIDE = 0


def take_over_from_outside(command: Sequence[str], env: Mapping[str, str]) -> None:
    """Replace this process with *command* when it was started from outside the container; else return.

    Whose launch a command is, is read from its parent (``core/operator_auth/owner_launch.py``), so a child of this
    process would be nobody's.
    """
    if os.getppid() == _OUTSIDE:
        os.execve(command[0], list(command), dict(env))  # noqa: S606 — no shell; this installation's own interpreter
