import socket

from teatree.utils import host_os
from teatree.utils.run import run_allowed_to_fail

# Duplicated from teatree.core.models.types to avoid circular import
# through Django model registration.
type Ports = dict[str, int]

# Docker publishes the host under these names to containers only when the container was
# started with ``--add-host=host.docker.internal:host-gateway``, which is why neither
# may be assumed and the fallback below exists.
_HOST_ALIASES = ("host.docker.internal", "gateway.docker.internal")

# The default bridge gateway, which is the host on a stock Linux daemon that
# publishes no alias at all.
_DEFAULT_BRIDGE_GATEWAY = "172.17.0.1"


def host_published_port_host() -> str:
    """The hostname that reaches a port published on the Docker HOST from here.

    ``localhost`` when running natively, which is the common case and unchanged.
    Inside a container that same name is the container's own loopback -- nothing is
    listening there, and a caller gets ECONNREFUSED against a port that is demonstrably
    open on the host -- so the host has to be named explicitly.

    The alias is PROBED: a stock Linux daemon resolves neither alias unless the container
    was started with ``--add-host``, and asking the resolver is the only answer that holds
    either way.
    """
    if not host_os.running_in_a_container():
        return "localhost"
    return _resolved_host_alias()


def _resolved_host_alias() -> str:
    """The first host alias this container's resolver answers, else the bridge gateway."""
    for alias in _HOST_ALIASES:
        try:
            socket.gethostbyname(alias)
        except OSError:
            continue
        return alias
    return _DEFAULT_BRIDGE_GATEWAY


def docker_host_address() -> str:
    """The address a container on this daemon reaches the host by.

    Natively a stock Linux daemon publishes no alias and the bridge gateway is the
    address. Inside a container the daemon's own resolver is the authority, so the alias
    is PROBED, exactly as in :func:`host_published_port_host`.
    """
    if host_os.running_in_a_container():
        return _resolved_host_alias()
    return _DEFAULT_BRIDGE_GATEWAY


COMPOSE_SERVICE_MAP: dict[str, tuple[str, int]] = {
    "web": ("backend", 8000),
    "frontend": ("frontend", 80),
    "db": ("postgres", 5432),
}


def get_service_port(
    compose_project: str,
    service: str,
    container_port: int,
    *,
    compose_file: str = "",
) -> int | None:
    cmd = ["docker", "compose", "-p", compose_project]
    if compose_file:
        cmd.extend(["-f", compose_file])
    cmd.extend(["port", service, str(container_port)])

    result = run_allowed_to_fail(cmd, expected_codes=None)
    if result.returncode != 0:
        return None
    output = result.stdout.strip() if isinstance(result.stdout, str) else ""
    if ":" not in output:
        return None
    _, _, port_str = output.rpartition(":")
    return int(port_str) if port_str.isdigit() else None


def get_worktree_ports(
    compose_project: str,
    *,
    compose_file: str = "",
) -> Ports:
    ports: Ports = {}
    for service, (name, container_port) in COMPOSE_SERVICE_MAP.items():
        host_port = get_service_port(compose_project, service, container_port, compose_file=compose_file)
        if host_port is not None:
            ports[name] = host_port
    return ports
