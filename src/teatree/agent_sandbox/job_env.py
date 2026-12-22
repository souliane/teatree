"""What a run's Job is placed with: its seat, the worker's instance and pod, and the conversation the run writes."""

from dataclasses import replace

from claude_agent_sdk import ClaudeAgentOptions

from teatree.agent_sandbox.kube_api import worker_pod_env
from teatree.agent_sandbox.placement import INSTANCE_SETTING, SESSION_SETTING, Seat
from teatree.core.overlay_loader import get_all_overlays
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.factory_instance import this_box


def seat_env(seat: Seat | None) -> dict[str, str]:
    return {**(seat.as_env() if seat is not None else {}), **_instance_env(), **worker_pod_env()}


def _instance_env() -> dict[str, str]:
    overlay = get_all_overlays().get(FACTORY_OVERLAY)
    name = this_box(overlay.config) if overlay is not None else ""
    return {INSTANCE_SETTING: name} if name else {}


def with_named_conversation(options: ClaudeAgentOptions) -> ClaudeAgentOptions:
    """*options* naming the worker-issued conversation their pod mounts; with none, the pod takes its run's name."""
    conversation = options.resume or options.session_id
    return replace(options, env={**options.env, SESSION_SETTING: conversation}) if conversation else options
