"""Where a pydantic_ai run executes its shell commands, and why a run cannot take that harness here."""

from typing import Any

from teatree.agents.harness_registry import HarnessBuildContext
from teatree.agents.lane_b.isolated_shell import IsolatedShell
from teatree.config import AgentHarness
from teatree.deploy_roles import in_process_agent_refusal


def overlay_sandbox() -> Any:  # noqa: ANN401 — the overlay's own sandbox, typed by the overlay
    from teatree.core.overlay_loader import get_all_overlays

    sandboxes = (overlay.agent_sandbox for overlay in get_all_overlays().values())
    return next((sandbox for sandbox in sandboxes if sandbox is not None), None)


def isolated_shell_for(context: HarnessBuildContext) -> IsolatedShell | None:
    """Where the phased run of *context* executes its shell commands, read while the harness is built."""
    if not context.phase or (sandbox := overlay_sandbox()) is None:
        return None
    return sandbox.isolated_shell(context.task.pk if context.task is not None else None)


def pydantic_ai_run_refusal(context: HarnessBuildContext) -> str:
    """Why a task or phased run takes no ``pydantic_ai`` harness here: its loop and tools run in this process."""
    if context.task is None and not context.phase:
        return ""
    return in_process_agent_refusal(f"the {AgentHarness.PYDANTIC_AI.value} harness")


def pydantic_ai_unavailable_reason(context: HarnessBuildContext) -> str | None:
    """Why a run cannot take this harness; the credential is resolved when the run opens."""
    if refusal := pydantic_ai_run_refusal(context):
        return refusal
    return None if (sandbox := overlay_sandbox()) is None else sandbox.isolation_refusal(context.phase)
