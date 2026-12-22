"""Run placement uses the worker's measured capacity. The template supplies the size of each run."""

import os
from collections.abc import Mapping
from pathlib import Path

from teatree.core.managers_admission import RunPlaces
from teatree.core.modelkit.phases import normalize_phase
from teatree.deploy_roles import agent_run_refusal, in_control_plane

RUN_SOCKETS_DIR_SETTING = "FACTORY_AGENT_RUN_SOCKETS_DIR"
LARGE_PHASES_SETTING = "FACTORY_LARGE_RUN_PHASES"
DEFAULT_RUN_SOCKETS_DIR = "/run/factory-agent-run-sockets"


def run_sockets_root(env: Mapping[str, str]) -> Path:
    return Path(env.get(RUN_SOCKETS_DIR_SETTING, DEFAULT_RUN_SOCKETS_DIR))


def run_places(env: Mapping[str, str] | None = None) -> RunPlaces | None:
    """Only the worker samples the host. A pod per run leaves no physical slot ceiling below the emergency stop."""
    source = os.environ if env is None else env
    return RunPlaces() if in_control_plane(source) and not agent_run_refusal(source) else None


def takes_a_large_place(phase: str | None, env: Mapping[str, str] | None = None) -> bool:
    """A phase can ask for larger pod resources without a separate admission quota."""
    source = os.environ if env is None else env
    if not phase or not in_control_plane(source):
        return False
    phases = source.get(LARGE_PHASES_SETTING, "").split(",")
    return normalize_phase(phase) in {normalize_phase(name.strip()) for name in phases if name.strip()}
