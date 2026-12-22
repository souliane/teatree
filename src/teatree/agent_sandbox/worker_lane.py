"""What a run that executes in the worker is given (the ``pydantic_ai`` lane).

The run's file tools and its teatree MCP tools run in the worker. Its shell commands do not: each one runs in the
agent slot the run is seated on, where the worker's database, bridge and keys are not mounted, as a CLI run's do.
A run with no seat is parked, not run with a shell in the worker. The admission steps that ready the worker's side
of a CLI run (hook repositories, forge refs) ready this one, and a phase that needs a login only a CLI child
receives is refused, never run without it. A cluster role takes no such run at all while the lane's loop is in the
worker (``deploy_roles.in_process_agent_refusal``).
"""

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path

from teatree.agent_sandbox.capability_check import capability_park
from teatree.agent_sandbox.dispatch_settlement import PARK_SECONDS, fail_dispatch, park_dispatch
from teatree.agent_sandbox.env_scope import scoped_env
from teatree.agent_sandbox.placement import TIMED_OUT_STATUS, CaptureLimits
from teatree.agent_sandbox.ref_prefetch import refs_park
from teatree.core.modelkit.phases import E2E_PHASE, normalize_phase
from teatree.core.models import Task, TaskAttempt

SLOT_WAIT_SECONDS = 120.0
E2E_REFUSED = "the e2e phase runs on the Claude CLI lane: only a CLI child receives the e2e logins"
NO_ISOLATED_SLOT = "the run's shell commands run in an isolated agent slot, and none is idle"
NO_CONFINED_FILE_TOOLS = "the run's file tools cannot open a path without following links on this host"
NO_SEAT = "the run holds no seat in an isolated agent slot for its shell commands"

type Capture = Callable[..., tuple[int, str]]


class SlotShell:
    def __init__(self, capture: Capture) -> None:
        self._capture = capture

    async def run(self, command: str, *, cwd: Path, env: Mapping[str, str], seconds: float) -> tuple[int, str]:
        status, output = await asyncio.to_thread(
            self._capture,
            ["shell", "-c", command],
            cwd=cwd,
            limits=CaptureLimits(SLOT_WAIT_SECONDS, seconds),
            env=scoped_env(env),
        )
        if status == TIMED_OUT_STATUS:
            raise TimeoutError
        return status, output


def worker_lane_admission(task: Task, *, seated: bool) -> TaskAttempt | None:
    if normalize_phase(task.phase) == E2E_PHASE:
        return fail_dispatch(task, E2E_REFUSED)
    if not seated:
        return park_dispatch(task, NO_SEAT, seconds=PARK_SECONDS)
    return capability_park(task) or refs_park(task)
