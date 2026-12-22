"""Whether this process is the owner's own launch, and who the owner is then.

A container exec starts a process whose parent is outside the pod's PID namespace, and no process inside the pod
starts such a child; the pod's own first process is not one. With no automation name in its environment, that launch
is a person's, and the overlay's ``mcp_stdio_person`` hook says whether this workload lets it be the owner.
"""

import os
from typing import TYPE_CHECKING

from teatree.agents.claude_lane import HARNESS_ENV_NAMES
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.session_identity import RUNNER_PID_ENV, RUNNER_SESSION_ENV
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV

if TYPE_CHECKING:
    from collections.abc import Callable

#: Each of these counts by being there at all, an empty value included.
AUTOMATION_ENV_NAMES = (DISPATCHED_AGENT_ENV, RUNNER_SESSION_ENV, RUNNER_PID_ENV, *HARNESS_ENV_NAMES)

#: ``getppid()`` where the parent is outside this PID namespace, as for the process a container exec starts.
_PARENT_OUTSIDE = 0
_FIRST_PROCESS = 1


def may_serve_the_owner() -> bool:
    """Started from outside this PID namespace and with no automation name; no process in here starts such a child."""
    started_outside = os.getppid() == _PARENT_OUTSIDE and os.getpid() != _FIRST_PROCESS
    return started_outside and not any(name in os.environ for name in AUTOMATION_ENV_NAMES)


def owner_of_this_launch() -> str:
    """The owner's key when this process is their own launch and an overlay names them for it; empty otherwise."""
    if not may_serve_the_owner():
        return ""
    hooks = (overlay.mcp_stdio_person for overlay in get_all_overlays().values())
    hook: Callable[[], str] | None = next((hook for hook in hooks if hook is not None), None)
    return "" if hook is None else hook()
