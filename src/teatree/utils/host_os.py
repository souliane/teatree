"""Whether this process runs inside a container."""

import os
from collections.abc import Mapping
from pathlib import Path

from teatree.deploy_roles import KUBERNETES_HOST_VARIABLE, ROLE_SETTING

CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))
_RUNTIME_CGROUP_MARKERS = frozenset({"docker", "containerd", "kubepods"})
PROC_ROOT = Path("/proc")

# The Linux kernel reserves PID_NS_INIT_INO for the initial PID namespace.
_INITIAL_PID_NAMESPACE = "pid:[4026531836]"


def pid_namespace_of(pid_dir: Path) -> str:
    try:
        return str((pid_dir / "ns/pid").readlink())
    except OSError:
        return ""


def container_status(
    markers: tuple[Path, ...] = CONTAINER_MARKERS,
    *,
    env: Mapping[str, str] = os.environ,
    proc_root: Path = PROC_ROOT,
) -> bool | None:
    """Container, host PID namespace, or unknown when the evidence is inconclusive."""
    if env.get(ROLE_SETTING) or env.get(KUBERNETES_HOST_VARIABLE) or any(marker.exists() for marker in markers):
        return True
    try:
        cgroup = (proc_root / "1/cgroup").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        cgroup = ""
    if any(marker in cgroup for marker in _RUNTIME_CGROUP_MARKERS):
        return True
    if pid_namespace_of(proc_root / "self") == _INITIAL_PID_NAMESPACE:
        return False
    return None


def running_in_a_container(
    markers: tuple[Path, ...] = CONTAINER_MARKERS,
    *,
    env: Mapping[str, str] = os.environ,
    proc_root: Path = PROC_ROOT,
) -> bool:
    return container_status(markers, env=env, proc_root=proc_root) is True
