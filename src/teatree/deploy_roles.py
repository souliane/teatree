"""The roles the one image serves, chosen per container by ``FACTORY_ROLE``: the one home of every role name.

A leaf beside ``deploy_layout``: the entrypoint runs ``python -m teatree.deploy_roles check "$FACTORY_ROLE"``
before it starts anything.
"""

import os
import sys
from collections.abc import Mapping, Sequence
from enum import StrEnum
from types import MappingProxyType
from typing import NamedTuple

from teatree.deploy_layout import GUNICORN_CONTROL_DIR
from teatree.setting_prefix import retired_names_refusal

ROLE_SETTING = "FACTORY_ROLE"
#: Kubernetes sets it in every pod, the run pods included.
KUBERNETES_HOST_VARIABLE = "KUBERNETES_SERVICE_HOST"
EX_USAGE = 64
EX_BAD_CALL = 2
EX_UNAVAILABLE = 69


class Role(StrEnum):
    INIT = "init"
    WAIT_FOR_INIT = "wait-for-init"
    ADMIN = "admin"
    SECRETS_WRITER = "secret-writer"
    WORKER = "worker"
    FORGE_WRITER = "forge-writer"
    AGENT_RUN = "agent-run"
    EGRESS_PROXY = "egress-proxy"
    SLACK_LISTENER = "slack-listener"
    MCP = "mcp"
    WEBHOOK_RECEIVER = "webhook-receiver"


#: The one role whose process starts agent runs, each in a run pod.
AGENT_ROLE = Role.WORKER
#: The agent programs a run pod executes.
AGENT_PROGRAMS = ("claude",)


class RoleNeeds(NamedTuple):
    modules: tuple[str, ...] = ()
    programs: tuple[str, ...] = ()


_DJANGO = ("django", "psycopg2")
#: What each role's start in the entrypoint runs or loads, checked at boot so a missing one is named first.
ROLE_NEEDS: Mapping[Role, RoleNeeds] = MappingProxyType(
    {
        Role.INIT: RoleNeeds(_DJANGO),
        Role.WAIT_FOR_INIT: RoleNeeds(),
        Role.ADMIN: RoleNeeds((*_DJANGO, "gunicorn", "teatree.admin_gunicorn", "teatree.wsgi")),
        Role.SECRETS_WRITER: RoleNeeds((*_DJANGO, "teatree.secret_writer")),
        Role.WORKER: RoleNeeds(_DJANGO, ("t3",)),
        Role.FORGE_WRITER: RoleNeeds((*_DJANGO, "gunicorn", "teatree.forge_writer.wsgi")),
        Role.AGENT_RUN: RoleNeeds(("teatree.agent_sandbox.run_boot",), AGENT_PROGRAMS),
        Role.EGRESS_PROXY: RoleNeeds(programs=("squid",)),
        Role.SLACK_LISTENER: RoleNeeds((*_DJANGO, "slack_sdk"), ("t3",)),
        Role.MCP: RoleNeeds((*_DJANGO, "mcp"), ("t3",)),
        Role.WEBHOOK_RECEIVER: RoleNeeds((*_DJANGO, "gunicorn", "teatree.webhook_receiver.wsgi")),
    }
)


def missing_needs(role: Role) -> list[str]:
    """The modules and programs *role* needs that this image lacks, found without importing or running any of them."""
    import shutil  # the boot check alone; the git guard loads this module for the role setting

    needs = ROLE_NEEDS[role]
    return [f"module {name}" for name in needs.modules if not _importable(name)] + [
        f"program {name}" for name in needs.programs if shutil.which(name) is None
    ]


def _importable(name: str) -> bool:
    from importlib.util import find_spec

    try:
        return find_spec(name) is not None
    except ImportError:
        return False


def deployed_role() -> bool:
    return bool(os.environ.get(ROLE_SETTING, "").strip())


def agent_run_refusal(env: Mapping[str, str] = os.environ) -> str:
    """Why this container starts no agent run; empty in the worker and where no role is set (a workstation)."""
    role = env.get(ROLE_SETTING, "").strip()
    if not role or role == AGENT_ROLE:
        return ""
    return f"this container serves the {role} role, and only the {AGENT_ROLE} role starts agent runs"


def in_control_plane(env: Mapping[str, str] | None = None) -> bool:
    """Whether this is a cluster role other than a run pod: agent runs, and what they write, run elsewhere."""
    source = os.environ if env is None else env
    role = source.get(ROLE_SETTING, "").strip()
    return bool(source.get(KUBERNETES_HOST_VARIABLE)) and role not in {"", Role.AGENT_RUN}


def in_process_agent_refusal(what: str, env: Mapping[str, str] | None = None) -> str:
    """Why *what* starts no agent in this process; empty outside the control plane.

    An agent run is a model driven with tools, a shell or file access, and in a cluster it runs in a run pod only, as
    does every ``claude`` child, one-shot turns included. A model call this process makes itself with none of the three
    (the eval judge's API call, a compaction summary) is not one.
    """
    if not in_control_plane(env):
        return ""
    return f"{what} would run an agent in this container, and an agent runs only in a run pod"


#: Every role the image starts under gunicorn, and its control socket; the receiver starts none.
GUNICORN_CONTROL_SOCKETS: Mapping[Role, str | None] = MappingProxyType(
    {
        Role.ADMIN: f"{GUNICORN_CONTROL_DIR}/{Role.ADMIN}.ctl",
        Role.FORGE_WRITER: f"{GUNICORN_CONTROL_DIR}/{Role.FORGE_WRITER}.ctl",
        Role.WEBHOOK_RECEIVER: None,
    }
)
CONTROL_SOCKET_FLAG = "--control-socket"
NO_CONTROL_SOCKET_FLAG = "--no-control-socket"


def gunicorn_control_flag(role: Role) -> str:
    socket = GUNICORN_CONTROL_SOCKETS[role]
    return NO_CONTROL_SOCKET_FLAG if socket is None else f"{CONTROL_SOCKET_FLAG}={socket}"


def _start_check(role: Role) -> int:
    if refusal := retired_names_refusal():
        sys.stderr.write(f"the {role} role cannot start: {refusal}\n")
        return EX_USAGE
    if missing := missing_needs(role):
        sys.stderr.write(f"the {role} role cannot start: this image lacks {', '.join(missing)}\n")
        return EX_UNAVAILABLE
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    match list(sys.argv[1:] if argv is None else argv):
        case ["check", name] if name in Role:
            return _start_check(Role(name))
        case ["check", name]:
            sys.stderr.write(f"{ROLE_SETTING}={name!r} is not a role this image serves: {', '.join(Role)}\n")
            return EX_USAGE
        case ["gunicorn-control", name] if name in GUNICORN_CONTROL_SOCKETS:
            sys.stdout.write(f"{gunicorn_control_flag(Role(name))}\n")
            return 0
        case ["gunicorn-control", name]:
            sys.stderr.write(f"{name!r} is not a role the image starts under gunicorn\n")
            return EX_USAGE
        case _:
            sys.stderr.write("usage: python -m teatree.deploy_roles check|gunicorn-control <role>\n")
            return EX_BAD_CALL


if __name__ == "__main__":
    raise SystemExit(main())
