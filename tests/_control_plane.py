"""How a test runs as a control-plane role: the two variables ``deploy_roles.in_control_plane`` reads."""

import pytest

from teatree.deploy_roles import KUBERNETES_HOST_VARIABLE, ROLE_SETTING, Role
from tests._machine_probe import pinned_capacity_inputs

#: The worker's, for a mapping handed to the code or laid over ``os.environ``.
CONTROL_PLANE = {KUBERNETES_HOST_VARIABLE: "10.0.0.1", ROLE_SETTING: Role.WORKER.value}


def enter_control_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in CONTROL_PLANE.items():
        monkeypatch.setenv(name, value)


def measured_places(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    monkeypatch.setattr(
        "teatree.core.admission.measured_runtime._fresh_state",
        lambda now: {"count": count, "decided_at": now, "reason": "headroom", "inputs": pinned_capacity_inputs()},
    )
